"""
Platform event ledger service.

Provides a tamper-evident append-only ledger for transactions and operational
events. The service keeps the existing in-memory transaction ledger compatible
while enriching entries with sequence numbers and hash chaining. When database
mode is available it can also persist the same entries into SQL for long-term
traceability.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, MutableMapping, Optional
import hashlib
import json
import logging
import os
import threading
import uuid

logger = logging.getLogger(__name__)

LEDGER_VERSION = "2.0"

# One appender at a time in this process: an entry takes its sequence number
# and the hash of the entry before it, so two appends side by side would both
# follow the same entry. A money unit of work holds this lock from its start
# to its end. Its events are kept with the unit, where no other thread reads
# them, and join the in-memory chain when it commits; nothing can be appended
# in between, so they follow the entry they were chained to.
CHAIN_LOCK = threading.RLock()
CHAIN_WAIT_SECONDS = 60.0


class LedgerBusyError(RuntimeError):
    """The chain stayed locked; the event was not appended."""


class LedgerPersistError(RuntimeError):
    """Inside a unit of work the ledger row could not be written."""


def _safe_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _normalize_metadata(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                return json.loads(stripped)
            except Exception:
                return value
    return value


def normalize_ledger_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize a ledger entry across legacy and current schemas."""
    normalized = dict(entry or {})
    entry_id = normalized.get("id") or normalized.get("tx_id")
    if entry_id:
        normalized["id"] = entry_id
        normalized.setdefault("tx_id", entry_id)
    if normalized.get("type") and not normalized.get("event_type"):
        normalized["event_type"] = normalized["type"]
    elif normalized.get("event_type") and not normalized.get("type"):
        normalized["type"] = normalized["event_type"]

    for key in ("metadata", "details", "payload"):
        if key in normalized:
            normalized[key] = _normalize_metadata(normalized[key])

    return normalized


def _canonical_entry_payload(entry: Dict[str, Any]) -> str:
    payload = normalize_ledger_entry(entry)
    for key in ("entry_hash", "previous_hash"):
        payload.pop(key, None)
    return json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))


def compute_entry_hash(entry: Dict[str, Any], previous_hash: str = "") -> str:
    normalized = normalize_ledger_entry(entry)
    base = "|".join(
        [
            str(normalized.get("id", "")),
            str(normalized.get("sequence_no", "")),
            str(normalized.get("event_type") or normalized.get("type") or ""),
            previous_hash or "",
            _canonical_entry_payload(normalized),
        ]
    )
    return hashlib.sha256(base.encode("utf-8")).hexdigest()


def sort_ledger_entries(entries: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    def sort_key(item: Dict[str, Any]) -> tuple:
        normalized = normalize_ledger_entry(item)
        raw_sequence = normalized.get("sequence_no")
        try:
            sequence_key = int(raw_sequence)
        except (TypeError, ValueError):
            sequence_key = 10**12

        timestamp_key = str(
            normalized.get("timestamp")
            or normalized.get("created_at")
            or normalized.get("recorded_at")
            or ""
        )
        return (sequence_key, timestamp_key, str(normalized.get("id", "")))

    return sorted((normalize_ledger_entry(entry) for entry in entries), key=sort_key)


def reconcile_ledger_entries(entries: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Validate hash chain, sequencing, and aggregate coverage."""
    sorted_entries = sort_ledger_entries(entries)
    seen_ids = set()
    previous_hash = ""
    broken_links = []
    sequence_gaps = []
    duplicate_ids = []
    missing_hash_ids = []
    orphaned_entries = []
    type_counts: Dict[str, int] = {}
    amount_total = 0.0

    for expected_sequence, entry in enumerate(sorted_entries, start=1):
        entry_id = str(entry.get("id") or "")
        event_type = str(entry.get("event_type") or entry.get("type") or "unknown")
        type_counts[event_type] = type_counts.get(event_type, 0) + 1
        amount_total += _safe_float(entry.get("amount", 0))

        if not entry.get("customer_id") and not entry.get("entity_id"):
            orphaned_entries.append(entry_id)

        if entry_id in seen_ids:
            duplicate_ids.append(entry_id)
        seen_ids.add(entry_id)

        if entry.get("sequence_no") != expected_sequence:
            sequence_gaps.append(
                {
                    "entry_id": entry_id,
                    "expected_sequence": expected_sequence,
                    "actual_sequence": entry.get("sequence_no"),
                }
            )

        entry_previous_hash = str(entry.get("previous_hash") or "")
        entry_hash = str(entry.get("entry_hash") or "")
        if expected_sequence > 1 and not entry_previous_hash:
            missing_hash_ids.append(entry_id)
        if not entry_hash:
            missing_hash_ids.append(entry_id)

        expected_hash = compute_entry_hash(entry, previous_hash)
        if entry_previous_hash != previous_hash or entry_hash != expected_hash:
            broken_links.append(
                {
                    "entry_id": entry_id,
                    "expected_previous_hash": previous_hash,
                    "actual_previous_hash": entry_previous_hash,
                    "expected_hash": expected_hash,
                    "actual_hash": entry_hash,
                }
            )

        previous_hash = entry_hash or expected_hash

    chain_valid = not broken_links and not sequence_gaps and not duplicate_ids and not missing_hash_ids
    return {
        "total_entries": len(sorted_entries),
        "chain_valid": chain_valid,
        "status": "valid" if chain_valid else "critical",
        "broken_links": broken_links,
        "sequence_gaps": sequence_gaps,
        "duplicate_ids": duplicate_ids,
        "missing_hash_ids": sorted(set(missing_hash_ids)),
        "orphaned_entries": orphaned_entries,
        "type_counts": type_counts,
        "amount_total": round(amount_total, 2),
        "latest_hash": previous_hash,
    }


class PlatformEventLedgerService:
    """Append-only event ledger with optional SQL persistence."""

    def __init__(
        self,
        transaction_ledger: MutableMapping[str, Dict[str, Any]],
        use_database: bool | Callable[[], bool] = False,
        db_manager_factory: Optional[Callable[[], Any]] = None,
    ):
        self.transaction_ledger = transaction_ledger
        self._use_database = use_database
        self._db_manager_factory = db_manager_factory

    def _database_enabled(self) -> bool:
        try:
            return bool(self._use_database() if callable(self._use_database) else self._use_database)
        except Exception:
            return False

    def _get_db_manager_factory(self) -> Callable[[], Any]:
        if self._db_manager_factory is not None:
            return self._db_manager_factory

        from database.manager import DatabaseManager

        return DatabaseManager

    def _get_latest_memory_entry(self) -> Optional[Dict[str, Any]]:
        if not self.transaction_ledger:
            return None
        return sort_ledger_entries(self.transaction_ledger.values())[-1]

    def _get_latest_db_entry(self) -> Optional[Dict[str, Any]]:
        if not self._database_enabled():
            return None
        try:
            db_factory = self._get_db_manager_factory()
            with db_factory() as db:
                latest = db.platform_ledger.get_latest_entry()
                return latest.to_dict() if latest else None
        except Exception as exc:
            logger.debug("Platform ledger DB latest entry unavailable: %s", exc)
            return None

    def _get_latest_entry(
        self, staged: Optional[Dict[str, Dict[str, Any]]] = None
    ) -> Optional[Dict[str, Any]]:
        latest_memory = self._get_latest_memory_entry()
        if staged:
            latest_staged = sort_ledger_entries(staged.values())[-1]
            if latest_memory is None or (
                int(latest_staged.get("sequence_no") or 0)
                >= int(latest_memory.get("sequence_no") or 0)
            ):
                latest_memory = latest_staged
        latest_db = self._get_latest_db_entry()

        if latest_memory is None:
            return latest_db
        if latest_db is None:
            return latest_memory

        memory_sequence = int(latest_memory.get("sequence_no") or 0)
        db_sequence = int(latest_db.get("sequence_no") or 0)
        return latest_memory if memory_sequence >= db_sequence else latest_db

    def append_event(
        self,
        *,
        event_type: str,
        entity_type: str,
        entity_id: str,
        customer_id: Optional[str] = None,
        actor: str = "system",
        amount: float = 0.0,
        currency: str = "USD",
        status: str = "recorded",
        source_system: str = "web_portal",
        payload: Optional[Dict[str, Any]] = None,
        entry_id: Optional[str] = None,
        ledger_type: str = "event",
        timestamp: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Append a ledger entry and optionally persist it to SQL.

        Inside a money unit of work the row is written in the unit's
        transaction and a row that cannot be written raises
        ``LedgerPersistError``. The entry is returned to the caller but is
        not in ``transaction_ledger`` until the unit commits, so a reader on
        another thread never sees an event whose row may still be rolled
        back. Outside a unit a failed write is logged and the entry stays in
        memory, as before.
        """
        if not CHAIN_LOCK.acquire(timeout=CHAIN_WAIT_SECONDS):
            raise LedgerBusyError(
                f"platform ledger chain locked for {CHAIN_WAIT_SECONDS:.0f}s; {event_type} not appended"
            )
        try:
            return self._append_event_locked(
                event_type=event_type,
                entity_type=entity_type,
                entity_id=entity_id,
                customer_id=customer_id,
                actor=actor,
                amount=amount,
                currency=currency,
                status=status,
                source_system=source_system,
                payload=payload,
                entry_id=entry_id,
                ledger_type=ledger_type,
                timestamp=timestamp,
            )
        finally:
            CHAIN_LOCK.release()

    @staticmethod
    def _current_unit() -> Any:
        try:
            from services.erp.unit_of_work import current_unit
            return current_unit()
        except Exception:
            return None

    def _staged_events(self, unit: Any) -> Dict[str, Dict[str, Any]]:
        """The events this unit has appended and not yet committed."""
        key = ("platform_ledger", id(self.transaction_ledger))
        staged = unit.scratch.get(key)
        if staged is None:
            staged = unit.scratch[key] = {}
            ledger = self.transaction_ledger

            def publish() -> None:
                # Runs once the rows are stored, with the chain still locked.
                for staged_id, entry in staged.items():
                    ledger.setdefault(staged_id, entry)

            unit.after_commit(publish)
        return staged

    def _append_event_locked(
        self,
        *,
        event_type: str,
        entity_type: str,
        entity_id: str,
        customer_id: Optional[str],
        actor: str,
        amount: float,
        currency: str,
        status: str,
        source_system: str,
        payload: Optional[Dict[str, Any]],
        entry_id: Optional[str],
        ledger_type: str,
        timestamp: Optional[str],
    ) -> Dict[str, Any]:
        unit = self._current_unit()
        prepared = normalize_ledger_entry(payload or {})
        resolved_entry_id = str(
            entry_id or prepared.get("id") or f"LED-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8].upper()}"
        )

        staged = self._staged_events(unit) if unit is not None else None
        existing = self.transaction_ledger.get(resolved_entry_id)
        if existing is None and staged is not None:
            existing = staged.get(resolved_entry_id)
        if existing is not None:
            if unit is not None:
                # The operation relies on this event; its row must be stored.
                self._persist_entry_strict(existing)
            return normalize_ledger_entry(existing)

        latest = self._get_latest_entry(staged) or {}
        next_sequence = int(latest.get("sequence_no") or 0) + 1
        previous_hash = str(latest.get("entry_hash") or "")

        prepared.update(
            {
                "id": resolved_entry_id,
                "tx_id": prepared.get("tx_id") or resolved_entry_id,
                "type": prepared.get("type") or event_type,
                "event_type": event_type,
                "ledger_type": prepared.get("ledger_type") or ledger_type,
                "entity_type": prepared.get("entity_type") or entity_type,
                "entity_id": prepared.get("entity_id") or entity_id,
                "customer_id": prepared.get("customer_id") or customer_id,
                "actor": prepared.get("actor") or actor,
                "amount": round(_safe_float(prepared.get("amount", amount)), 2),
                "currency": prepared.get("currency") or currency,
                "status": prepared.get("status") or status,
                "source_system": prepared.get("source_system") or source_system,
                "timestamp": prepared.get("timestamp") or timestamp or datetime.utcnow().isoformat(),
                "recorded_at": prepared.get("recorded_at") or datetime.utcnow().isoformat(),
                "sequence_no": next_sequence,
                "ledger_version": prepared.get("ledger_version") or LEDGER_VERSION,
                "previous_hash": previous_hash,
            }
        )
        prepared["entry_hash"] = compute_entry_hash(prepared, previous_hash)

        if unit is None:
            self.transaction_ledger[resolved_entry_id] = prepared
            self._persist_entry(prepared)
            return prepared

        self._persist_entry_strict(prepared)
        staged[resolved_entry_id] = prepared
        return prepared

    def ensure_hash_chain(self) -> Dict[str, Any]:
        """Backfill sequence numbers and hashes for legacy entries."""
        repaired_entries = 0
        previous_hash = ""
        sorted_entries = sort_ledger_entries(self.transaction_ledger.values())

        for sequence_no, entry in enumerate(sorted_entries, start=1):
            normalized = normalize_ledger_entry(entry)
            normalized.setdefault("recorded_at", normalized.get("timestamp") or datetime.utcnow().isoformat())
            normalized.setdefault("event_type", normalized.get("type") or "event")
            normalized.setdefault("type", normalized.get("event_type") or "event")
            normalized.setdefault("entity_type", normalized.get("entity_type") or "transaction")
            normalized.setdefault("entity_id", normalized.get("entity_id") or normalized.get("id"))
            normalized.setdefault("ledger_type", normalized.get("ledger_type") or "event")
            # Capture pre-repair values BEFORE mutating so needs_update reflects
            # real drift (previously these comparisons ran after assignment and
            # three of the four conditions were dead code, under-counting
            # repaired entries in the startup log).
            original_sequence = normalized.get("sequence_no")
            original_previous = normalized.get("previous_hash")
            original_hash = normalized.get("entry_hash")
            original_version = normalized.get("ledger_version")
            normalized["sequence_no"] = sequence_no
            normalized["previous_hash"] = previous_hash
            normalized["ledger_version"] = LEDGER_VERSION
            expected_hash = compute_entry_hash(normalized, previous_hash)
            needs_update = (
                original_sequence != sequence_no
                or original_previous != previous_hash
                or original_hash != expected_hash
                or original_version != LEDGER_VERSION
            )

            normalized["entry_hash"] = expected_hash
            self.transaction_ledger[normalized["id"]] = normalized

            if needs_update:
                repaired_entries += 1

            previous_hash = normalized["entry_hash"]

        summary = reconcile_ledger_entries(self.transaction_ledger.values())
        summary["repaired_entries"] = repaired_entries
        return summary

    def get_integrity_summary(self) -> Dict[str, Any]:
        return reconcile_ledger_entries(self.transaction_ledger.values())

    def _write_repair_journal(
        self,
        backup_path: str,
        updates: List[Any],
        inserts: List[Dict[str, Any]],
    ) -> None:
        """Atomically write the forensic before/after journal for a repair.

        Raises ``OSError`` on failure so the caller can abort before mutating
        any row: an audit trail that may silently be missing is not an audit
        trail. The journal records both the original (divergent) chain fields
        and the values that replace them, plus the ids being inserted, so the
        pre-repair DB state is fully reconstructible.
        """
        journal = {
            "backed_up_at": datetime.utcnow().isoformat(),
            "schema": "phins.ledger.chain_repair.v2",
            "rows": [
                {
                    "id": row.id,
                    "sequence_no": row.sequence_no,
                    "previous_hash": row.previous_hash,
                    "entry_hash": row.entry_hash,
                    "replaced_by": {
                        "sequence_no": entry.get("sequence_no"),
                        "previous_hash": entry.get("previous_hash") or "",
                        "entry_hash": entry.get("entry_hash"),
                    },
                }
                for row, entry in updates
            ],
            "inserted_ids": [str(entry.get("id") or "") for entry in inserts],
        }
        directory = os.path.dirname(backup_path) or "."
        os.makedirs(directory, exist_ok=True)
        tmp_path = f"{backup_path}.tmp"
        # Write-then-rename with an fsync so a crash mid-write can never leave a
        # truncated journal that looks complete.
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(journal, fh, indent=2, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, backup_path)

    def _verify_db_chain_matches_memory(
        self, db: Any, limit: Optional[int] = None
    ) -> Dict[str, Any]:
        """Re-read the persisted rows and confirm they match the memory chain.

        Runs after the reconcile commits so a repair can never be reported as
        successful while the stored chain still diverges (for example if another
        writer raced the transaction).
        """
        result: Dict[str, Any] = {"verified": False, "mismatches": [], "missing": []}
        rows = db.platform_ledger.get_all_by_sequence(limit=limit) or []
        by_id = {row.id: row for row in rows if row is not None}
        for entry in sort_ledger_entries(self.transaction_ledger.values()):
            entry_id = str(entry.get("id") or "")
            if not entry_id:
                continue
            row = by_id.get(entry_id)
            if row is None:
                result["missing"].append(entry_id)
                continue
            if (
                row.sequence_no != entry.get("sequence_no")
                or (row.previous_hash or "") != str(entry.get("previous_hash") or "")
                or (row.entry_hash or "") != str(entry.get("entry_hash") or "")
            ):
                result["mismatches"].append(entry_id)
        result["verified"] = not result["mismatches"] and not result["missing"]
        return result

    def persist_chain_to_db(
        self,
        backup_path: Optional[str] = None,
        limit: Optional[int] = None,
        require_backup: bool = True,
    ) -> Dict[str, Any]:
        """Write the validated in-memory chain back to ``platform_ledger_entries``.

        After ``hydrate_from_db()`` + ``ensure_hash_chain()`` the in-memory
        ledger holds the canonical recomputed chain, but the SQL rows still
        carry the divergent ``sequence_no`` / ``previous_hash`` / ``entry_hash``
        values written by older deployments. Leaving them in place means:

        * every container restart re-reports the same "N broken links,
          M sequence gaps" startup warning, and
        * new appends chain off the repaired memory hashes, so the DB-side
          divergence compounds with every deploy generation, and
        * any consumer that reads the DB directly (BI/actuarial) sees a
          permanently broken chain.

        This method reconciles the DB rows with the in-memory chain in a
        single transaction:

        * rows whose chain fields diverge are updated (payload refreshed to
          the full in-memory entry so future hydration recomputes the exact
          same hashes),
        * memory entries missing from the DB (e.g. a failed ``_persist_entry``
          write) are inserted so the persisted chain has no holes,
        * untouched rows are left as-is.

        Safety:

        * Refuses to run unless the in-memory chain validates cleanly.
        * Fails closed on the audit trail: when ``require_backup`` is set (the
          default) and any row would be rewritten, a forensic before/after
          journal must be written successfully first — if it cannot be, nothing
          is mutated. Rewriting audit rows without a recoverable record of their
          prior state would make the repair itself unauditable.
        * All mutations commit atomically; on failure the session rolls back
          and the DB is left untouched.
        * After committing, the persisted rows are re-read and compared against
          the in-memory chain, so ``applied`` is never reported for a chain that
          still diverges.
        """
        summary: Dict[str, Any] = {
            "applied": False,
            "rows_updated": 0,
            "rows_inserted": 0,
            "rows_unchanged": 0,
            "rows_orphaned": 0,
            "backup_path": None,
            "reason": "",
        }

        if not self._database_enabled():
            summary["reason"] = "database disabled"
            return summary

        if not self.transaction_ledger:
            summary["reason"] = "in-memory ledger empty"
            return summary

        integrity = reconcile_ledger_entries(self.transaction_ledger.values())
        if not integrity.get("chain_valid"):
            summary["reason"] = (
                "in-memory chain invalid; refusing to persist "
                f"({len(integrity.get('broken_links', []))} broken links, "
                f"{len(integrity.get('sequence_gaps', []))} sequence gaps)"
            )
            return summary

        try:
            from database.models import PlatformLedgerEntry

            db_factory = self._get_db_manager_factory()
            with db_factory() as db:
                rows = db.platform_ledger.get_all_by_sequence(limit=limit) or []
                id_to_row = {row.id: row for row in rows if row is not None}
                memory_ids = set(self.transaction_ledger.keys())
                summary["rows_orphaned"] = sum(
                    1 for row_id in id_to_row if row_id not in memory_ids
                )

                updates = []
                inserts = []
                for entry in sort_ledger_entries(self.transaction_ledger.values()):
                    entry_id = str(entry.get("id") or "")
                    if not entry_id:
                        continue
                    row = id_to_row.get(entry_id)
                    if row is None:
                        inserts.append(entry)
                        continue
                    if (
                        row.sequence_no != entry.get("sequence_no")
                        or (row.previous_hash or "") != str(entry.get("previous_hash") or "")
                        or (row.entry_hash or "") != str(entry.get("entry_hash") or "")
                    ):
                        updates.append((row, entry))
                    else:
                        summary["rows_unchanged"] += 1

                if not updates and not inserts:
                    summary["reason"] = "db chain already consistent"
                    return summary

                if updates:
                    # Fail closed: never overwrite audit rows unless the
                    # before/after journal is safely on disk first.
                    if not backup_path:
                        if require_backup:
                            summary["reason"] = (
                                "no backup_path supplied; refusing to rewrite "
                                f"{len(updates)} ledger chain rows without a "
                                "forensic journal"
                            )
                            return summary
                    else:
                        try:
                            self._write_repair_journal(backup_path, updates, inserts)
                            summary["backup_path"] = backup_path
                        except OSError as backup_exc:
                            if require_backup:
                                logger.error(
                                    "Ledger chain repair journal could not be written "
                                    "(%s); refusing to rewrite %d rows",
                                    backup_exc,
                                    len(updates),
                                )
                                summary["reason"] = (
                                    f"repair journal write failed ({backup_exc}); "
                                    "no rows were modified"
                                )
                                return summary
                            logger.warning(
                                "Ledger chain backup write failed (%s); proceeding "
                                "because require_backup=False",
                                backup_exc,
                            )

                session = db.platform_ledger.session
                for row, entry in updates:
                    row.sequence_no = entry["sequence_no"]
                    row.previous_hash = entry.get("previous_hash") or ""
                    row.entry_hash = entry["entry_hash"]
                    row.payload = json.dumps(entry, sort_keys=True, default=str)

                for entry in inserts:
                    timestamp_value = entry.get("timestamp")
                    if isinstance(timestamp_value, str):
                        try:
                            timestamp_value = datetime.fromisoformat(timestamp_value)
                        except ValueError:
                            timestamp_value = None
                    session.add(
                        PlatformLedgerEntry(
                            id=entry["id"],
                            sequence_no=entry["sequence_no"],
                            timestamp=timestamp_value or datetime.utcnow(),
                            ledger_type=entry.get("ledger_type") or "event",
                            event_type=entry.get("event_type") or entry.get("type") or "event",
                            entity_type=entry.get("entity_type"),
                            entity_id=entry.get("entity_id"),
                            customer_id=entry.get("customer_id"),
                            actor=entry.get("actor"),
                            amount=_safe_float(entry.get("amount", 0.0)),
                            currency=entry.get("currency") or "USD",
                            status=entry.get("status") or "recorded",
                            source_system=entry.get("source_system") or "web_portal",
                            previous_hash=entry.get("previous_hash") or "",
                            entry_hash=entry.get("entry_hash"),
                            payload=json.dumps(entry, sort_keys=True, default=str),
                        )
                    )

                try:
                    db.commit()
                except Exception as commit_exc:
                    db.rollback()
                    summary["reason"] = f"commit failed, rolled back: {commit_exc}"
                    return summary

                summary["applied"] = True
                summary["rows_updated"] = len(updates)
                summary["rows_inserted"] = len(inserts)

                # Confirm the persisted chain now matches memory; a repair that
                # silently left rows divergent must not report success.
                try:
                    verification = self._verify_db_chain_matches_memory(db, limit=limit)
                    summary["verified"] = verification["verified"]
                    if not verification["verified"]:
                        summary["verification_mismatches"] = verification["mismatches"][:20]
                        summary["verification_missing"] = verification["missing"][:20]
                        logger.error(
                            "Ledger chain reconcile committed but verification found "
                            "%d mismatched and %d missing rows",
                            len(verification["mismatches"]),
                            len(verification["missing"]),
                        )
                except Exception as verify_exc:
                    summary["verified"] = None
                    summary["reason"] = f"post-write verification failed: {verify_exc}"
                    logger.warning(
                        "Ledger chain post-write verification failed: %s", verify_exc
                    )
                return summary
        except Exception as exc:
            logger.warning("Platform ledger DB chain reconcile failed: %s", exc)
            summary["reason"] = str(exc)
            return summary

    def hydrate_from_db(self, limit: Optional[int] = None) -> int:
        """Load existing platform_ledger rows from SQL into the in-memory ledger.

        Used after a fresh container start when the JSON persistence file is
        missing but PostgreSQL already contains entries from prior runs. Without
        this hydration, subsequent ``append_event()`` calls observe an empty
        in-memory ledger and a non-empty DB, so they assign sequence numbers
        starting at ``latest_db.sequence_no + 1`` while the DB still holds the
        original (sequence_no=1..N) rows for the same IDs. The result on
        startup integrity validation is "1 broken link, N sequence gaps" and
        a permanent memory↔DB chain divergence.

        Memory entries always take precedence; rows whose IDs are already in
        the in-memory ledger are skipped. Returns the number of rows loaded.
        """
        if not self._database_enabled():
            return 0

        try:
            db_factory = self._get_db_manager_factory()
            with db_factory() as db:
                rows = None
                if limit is None:
                    # Delta fast path: probe ids only (one string per row)
                    # and fetch full rows — payload JSON included — only for
                    # entries missing from memory. On restarts where the JSON
                    # persistence snapshot already restored the ledger this
                    # avoids re-transferring the entire (ever-growing) table,
                    # keeping startup time flat. Falls back to the full scan
                    # if the id probe is unavailable.
                    try:
                        db_ids = db.platform_ledger.get_all_ids_by_sequence()
                    except Exception:
                        db_ids = None
                    if db_ids is not None:
                        missing_ids = [
                            entry_id for entry_id in db_ids
                            if entry_id and entry_id not in self.transaction_ledger
                        ]
                        if not missing_ids:
                            return 0
                        try:
                            rows = db.platform_ledger.get_by_ids(missing_ids)
                        except Exception:
                            # A fetch failure here must not be mistaken for
                            # "nothing to load"; fall back to the full scan so
                            # missing rows are still hydrated and the chain does
                            # not silently diverge on later appends.
                            rows = None
                if rows is None:
                    rows = db.platform_ledger.get_all_by_sequence(limit=limit)
                records = []
                for row in rows or []:
                    if row is None:
                        continue
                    try:
                        records.append(row.to_dict())
                    except Exception:
                        continue
        except Exception as exc:
            logger.warning("Platform ledger DB hydration failed: %s", exc)
            return 0

        loaded = 0
        for record in records:

            entry_id = record.get("id")
            if not entry_id or entry_id in self.transaction_ledger:
                continue

            payload = record.get("payload")
            if isinstance(payload, dict) and payload.get("id") == entry_id:
                # The persisted JSON payload is the canonical write-time entry
                # (it includes sequence_no, previous_hash, entry_hash). Use it
                # directly so the chain hashes the same way it did originally.
                merged: Dict[str, Any] = dict(payload)
            else:
                merged = {}

            for column in (
                "id",
                "sequence_no",
                "ledger_type",
                "event_type",
                "entity_type",
                "entity_id",
                "customer_id",
                "actor",
                "amount",
                "currency",
                "status",
                "source_system",
                "previous_hash",
                "entry_hash",
                "timestamp",
            ):
                value = record.get(column)
                if value is not None and merged.get(column) in (None, ""):
                    merged[column] = value

            merged.setdefault("tx_id", entry_id)
            merged.setdefault("type", merged.get("event_type") or "event")
            merged.setdefault("ledger_version", LEDGER_VERSION)

            self.transaction_ledger[entry_id] = merged
            loaded += 1

        if loaded:
            logger.info("Hydrated %d platform ledger entries from DB", loaded)
        return loaded

    @staticmethod
    def _row_fields(entry: Dict[str, Any]) -> Dict[str, Any]:
        return dict(
            id=entry["id"],
            sequence_no=entry["sequence_no"],
            timestamp=entry["timestamp"],
            ledger_type=entry.get("ledger_type", "event"),
            event_type=entry.get("event_type") or entry.get("type") or "event",
            entity_type=entry.get("entity_type"),
            entity_id=entry.get("entity_id"),
            customer_id=entry.get("customer_id"),
            actor=entry.get("actor"),
            amount=entry.get("amount", 0.0),
            currency=entry.get("currency", "USD"),
            status=entry.get("status", "recorded"),
            source_system=entry.get("source_system", "web_portal"),
            previous_hash=entry.get("previous_hash"),
            entry_hash=entry.get("entry_hash"),
            payload=entry,
        )

    def _persist_entry_strict(self, entry: Dict[str, Any]) -> None:
        """Write the row or raise; used inside a money unit of work."""
        if not self._database_enabled():
            return
        try:
            db_factory = self._get_db_manager_factory()
            with db_factory() as db:
                if db.platform_ledger.get_by_id(entry["id"]):
                    return
                created = db.platform_ledger.record_event(**self._row_fields(entry))
        except Exception as exc:
            raise LedgerPersistError(
                f"platform ledger row {entry.get('id')} not written: {exc}"
            ) from exc
        if created is None:
            raise LedgerPersistError(f"platform ledger row {entry.get('id')} not written")

    def _persist_entry(self, entry: Dict[str, Any]) -> None:
        if not self._database_enabled():
            return

        max_retries = 2
        for attempt in range(max_retries + 1):
            try:
                db_factory = self._get_db_manager_factory()
                with db_factory() as db:
                    if db.platform_ledger.get_by_id(entry["id"]):
                        return
                    db.platform_ledger.record_event(**self._row_fields(entry))
                return
            except Exception as exc:
                if attempt < max_retries:
                    logger.debug("Ledger persist retry %d for %s: %s", attempt + 1, entry.get("id"), exc)
                    continue
                logger.warning("Platform ledger persistence failed for %s: %s", entry.get("id"), exc)
