"""
Agent Artifact Repository

Data access for the generic durable agent-state table (``agent_artifacts``,
A4). Payloads are stored as canonical JSON with a sha256 checksum; rows whose
checksum does not match on read are reported and skipped rather than served.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from .base import BaseRepository
from database.models import AgentArtifact

logger = logging.getLogger(__name__)


def canonical_payload(payload: Any) -> Tuple[str, str]:
    """Deterministic JSON + sha256 for an artifact payload."""
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return text, hashlib.sha256(text.encode('utf-8')).hexdigest()


# ``(id, agent_id, kind, checksum the caller holds, payload to store)``: a row
# that must still be the caller's in the transaction that makes a write.
Guard = Tuple[str, str, str, Optional[str], Any]


class AgentArtifactRepository(BaseRepository):
    """Repository for durable agent artifacts."""

    def __init__(self, session):
        super().__init__(AgentArtifact, session)

    def upsert(self, artifact_id: str, *, agent_id: str, kind: str, payload: Any,
               subject_type: Optional[str] = None, subject_id: Optional[str] = None) -> bool:
        """Insert or replace the artifact. Returns True when the row is durable."""
        text, digest = canonical_payload(payload)
        try:
            row = self.session.get(AgentArtifact, artifact_id)
            if row is None:
                row = AgentArtifact(
                    id=artifact_id, agent_id=agent_id, kind=kind,
                    subject_type=subject_type, subject_id=subject_id,
                    payload_json=text, checksum=digest,
                )
                self.session.add(row)
            else:
                if row.payload_json == text and row.agent_id == agent_id and row.kind == kind:
                    return True  # identical; do not bump updated_date
                row.agent_id = agent_id
                row.kind = kind
                # Subject metadata is only replaced when the caller supplies it.
                if subject_type is not None:
                    row.subject_type = subject_type
                if subject_id is not None:
                    row.subject_id = subject_id
                row.payload_json = text
                row.checksum = digest
                row.updated_date = datetime.utcnow()
            self.session.commit()
            return True
        except SQLAlchemyError as exc:
            logger.error("agent_artifacts upsert failed for %s: %s", artifact_id, exc)
            self.session.rollback()
            raise

    def _verified(self, row: AgentArtifact) -> Optional[Any]:
        digest = hashlib.sha256((row.payload_json or '').encode('utf-8')).hexdigest()
        if digest != row.checksum:
            logger.error("agent_artifacts checksum mismatch for %s (%s/%s); row skipped",
                         row.id, row.agent_id, row.kind)
            return None
        return json.loads(row.payload_json)

    def iter_payloads(self, agent_id: str, kind: Optional[str] = None,
                      since: Optional[datetime] = None
                      ) -> Iterable[Tuple[str, Any, Optional[datetime], Dict[str, Any]]]:
        """Yield ``(id, payload, updated_date, meta)`` for an agent's artifacts.

        ``since`` restricts to rows updated at or after that instant (the
        store's incremental hydration); ``None`` is the full set.
        """
        try:
            query = self.session.query(AgentArtifact).filter(AgentArtifact.agent_id == agent_id)
            if kind:
                query = query.filter(AgentArtifact.kind == kind)
            if since is not None:
                query = query.filter(AgentArtifact.updated_date >= since)
            rows = query.order_by(AgentArtifact.updated_date.asc()).all()
        except SQLAlchemyError as exc:
            logger.error("agent_artifacts load failed for %s/%s: %s", agent_id, kind, exc)
            raise
        for row in rows:
            payload = self._verified(row)
            if payload is None:
                continue
            yield row.id, payload, row.updated_date, {
                'kind': row.kind, 'subject_type': row.subject_type, 'subject_id': row.subject_id,
                'created_date': row.created_date,
            }

    def get_payload(self, artifact_id: str) -> Optional[Any]:
        row = self.session.get(AgentArtifact, artifact_id)
        return self._verified(row) if row is not None else None

    def load_checked(self, artifact_id: str) -> Tuple[str, Optional[Any]]:
        """``('ok', payload)``, ``('missing', None)`` or ``('mismatch', None)``.

        Unlike :meth:`get_payload`, a row whose checksum fails is reported as
        such, so a caller can refuse to write over it.
        """
        row = self.session.get(AgentArtifact, artifact_id, populate_existing=True)
        if row is None:
            return 'missing', None
        payload = self._verified(row)
        if payload is None:
            return 'mismatch', None
        return 'ok', payload

    def insert_new(self, artifact_id: str, *, agent_id: str, kind: str, payload: Any,
                   subject_type: Optional[str] = None, subject_id: Optional[str] = None) -> bool:
        """Insert the artifact only when no row has this id. Returns False when one does.

        For write-once records: unlike :meth:`upsert`, an existing row is never
        replaced, whatever its payload and whether or not its checksum holds.
        """
        text, digest = canonical_payload(payload)
        try:
            if self.session.get(AgentArtifact, artifact_id) is not None:
                return False
            self.session.add(AgentArtifact(
                id=artifact_id, agent_id=agent_id, kind=kind,
                subject_type=subject_type, subject_id=subject_id,
                payload_json=text, checksum=digest,
            ))
            self.session.commit()
            return True
        except IntegrityError:
            # Another writer inserted the id between the check and the commit.
            self.session.rollback()
            return False
        except SQLAlchemyError as exc:
            logger.error("agent_artifacts insert failed for %s: %s", artifact_id, exc)
            self.session.rollback()
            raise

    def checked_for_subject(self, agent_id: str, kind: str, subject_type: str,
                            subject_id: str) -> List[Tuple[str, str, Optional[Any]]]:
        """``(id, 'ok' | 'mismatch', payload)`` for every artifact about one subject.

        A row whose checksum fails is listed as ``mismatch`` with no payload,
        so a caller can report it and refuse to write over it.
        """
        try:
            rows = (self.session.query(AgentArtifact)
                    .filter(AgentArtifact.agent_id == agent_id, AgentArtifact.kind == kind,
                            AgentArtifact.subject_type == subject_type,
                            AgentArtifact.subject_id == subject_id)
                    .order_by(AgentArtifact.created_date.asc(), AgentArtifact.id.asc())
                    .populate_existing()
                    .all())
        except SQLAlchemyError as exc:
            logger.error("agent_artifacts load failed for %s/%s %s: %s", agent_id, kind, subject_id, exc)
            raise
        found: List[Tuple[str, str, Optional[Any]]] = []
        for row in rows:
            payload = self._verified(row)
            found.append((row.id, 'ok' if payload is not None else 'mismatch', payload))
        return found

    def read_sealed(self, artifact_id: str) -> Optional[Tuple[str, str]]:
        """``(payload_json, checksum)`` as stored now, or None when no row exists.

        A column read, so a row this session loaded earlier is not answered
        from the session.
        """
        found = self.session.execute(
            select(AgentArtifact.payload_json, AgentArtifact.checksum)
            .where(AgentArtifact.id == artifact_id)
        ).first()
        return (found[0] or '', found[1] or '') if found is not None else None

    # -- sealed records (money books) ---------------------------------------
    #
    # ``upsert`` and ``iter_payloads`` serve advisory agent state: a row whose
    # checksum fails is skipped on read and replaced on the next write. A money
    # record needs the opposite: the broken row is named to the caller and is
    # never written over or deleted.

    def iter_checked(self, agent_id: str, kind: str
                     ) -> Iterable[Tuple[str, bool, Optional[Any]]]:
        """Yield ``(id, intact, payload)`` for every row, oldest first.

        ``intact`` is False (and ``payload`` None) for a row whose checksum
        does not match its payload; the row is reported, not skipped.
        """
        try:
            rows = (self.session.query(AgentArtifact)
                    .filter(AgentArtifact.agent_id == agent_id, AgentArtifact.kind == kind)
                    .order_by(AgentArtifact.created_date.asc(), AgentArtifact.id.asc())
                    .populate_existing()
                    .all())
        except SQLAlchemyError as exc:
            logger.error("agent_artifacts load failed for %s/%s: %s", agent_id, kind, exc)
            raise
        for row in rows:
            payload = self._verified(row)
            yield row.id, payload is not None, payload

    def _swap(self, artifact_id: str, *, agent_id: str, kind: str,
              expected_checksum: Optional[str], payload: Any) -> bool:
        """Store ``payload`` only where the row is as the caller last saw it.

        ``expected_checksum`` None means no row may exist. The test and the
        write are one statement, so two callers cannot both succeed. Nothing
        is committed here; a lost insert rolls the session back.
        """
        text, digest = canonical_payload(payload)
        if expected_checksum is None:
            try:
                self.session.add(AgentArtifact(
                    id=artifact_id, agent_id=agent_id, kind=kind,
                    payload_json=text, checksum=digest,
                ))
                self.session.flush()
            except IntegrityError:
                self.session.rollback()
                return False
            return True
        result = self.session.execute(
            update(AgentArtifact)
            .where(AgentArtifact.id == artifact_id,
                   AgentArtifact.agent_id == agent_id,
                   AgentArtifact.kind == kind,
                   AgentArtifact.checksum == expected_checksum)
            .values(payload_json=text, checksum=digest, updated_date=datetime.utcnow())
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    def swap_payload(self, artifact_id: str, *, agent_id: str, kind: str,
                     expected_checksum: Optional[str], payload: Any) -> bool:
        """Compare-and-swap one row and commit. True when this caller won."""
        try:
            won = self._swap(artifact_id, agent_id=agent_id, kind=kind,
                             expected_checksum=expected_checksum, payload=payload)
            if won:
                self.session.commit()
            return won
        except SQLAlchemyError as exc:
            logger.error("agent_artifacts swap failed for %s: %s", artifact_id, exc)
            self.session.rollback()
            raise

    def _guard_holds(self, guard: Optional[Guard]) -> bool:
        if guard is None:
            return True
        guard_id, guard_agent, guard_kind, held, renewed = guard
        return self._swap(guard_id, agent_id=guard_agent, kind=guard_kind,
                          expected_checksum=held, payload=renewed)

    def put_checked(self, artifact_id: str, *, agent_id: str, kind: str,
                    payload: Any, guard: Optional[Guard] = None) -> str:
        """Insert or replace one sealed record.

        Returns ``'written'``, ``'unchanged'``, ``'mismatch'`` (the stored row's
        checksum fails; nothing is written), ``'foreign'`` (the id belongs to
        another agent or kind; nothing is written) or ``'guard_lost'`` (the
        guard row is no longer the caller's; nothing is written). The guard row
        is tested and renewed in the transaction that makes the write, and is
        not touched when there is nothing to write.
        """
        text, digest = canonical_payload(payload)
        try:
            row = self.session.get(AgentArtifact, artifact_id, populate_existing=True)
            if row is not None:
                if row.agent_id != agent_id or row.kind != kind:
                    return 'foreign'
                if self._verified(row) is None:
                    return 'mismatch'
                if row.payload_json == text:
                    return 'unchanged'
            if not self._guard_holds(guard):
                return 'guard_lost'
            if row is None:
                self.session.add(AgentArtifact(
                    id=artifact_id, agent_id=agent_id, kind=kind,
                    payload_json=text, checksum=digest,
                ))
            else:
                row.payload_json = text
                row.checksum = digest
                row.updated_date = datetime.utcnow()
            self.session.commit()
            return 'written'
        except SQLAlchemyError as exc:
            logger.error("agent_artifacts sealed write failed for %s: %s", artifact_id, exc)
            self.session.rollback()
            raise

    def delete_checked(self, artifact_id: str, *, agent_id: str, kind: str,
                       guard: Optional[Guard] = None) -> str:
        """Delete one sealed record.

        Returns ``'deleted'``, ``'missing'``, ``'mismatch'``, ``'foreign'`` or
        ``'guard_lost'``; a row whose checksum fails, or that belongs
        elsewhere, is left in place.
        """
        try:
            row = self.session.get(AgentArtifact, artifact_id, populate_existing=True)
            if row is None:
                return 'missing'
            if row.agent_id != agent_id or row.kind != kind:
                return 'foreign'
            if self._verified(row) is None:
                return 'mismatch'
            if not self._guard_holds(guard):
                return 'guard_lost'
            self.session.delete(row)
            self.session.commit()
            return 'deleted'
        except SQLAlchemyError as exc:
            logger.error("agent_artifacts sealed delete failed for %s: %s", artifact_id, exc)
            self.session.rollback()
            raise

    def delete_artifact(self, artifact_id: str) -> bool:
        try:
            deleted = (self.session.query(AgentArtifact)
                       .filter(AgentArtifact.id == artifact_id)
                       .delete(synchronize_session=False))
            self.session.commit()
            return bool(deleted)
        except SQLAlchemyError as exc:
            logger.error("agent_artifacts delete failed for %s: %s", artifact_id, exc)
            self.session.rollback()
            raise

    def count_for(self, agent_id: str, kind: Optional[str] = None) -> int:
        query = self.session.query(AgentArtifact).filter(AgentArtifact.agent_id == agent_id)
        if kind:
            query = query.filter(AgentArtifact.kind == kind)
        return query.count()

    def prune(self, agent_id: str, kind: str, keep: int) -> List[str]:
        """Delete the oldest rows beyond ``keep`` (by ``created_date``).

        Returns the deleted ids so the caller can drop them from its cache.
        Retention is an advisory-artifact rule; the authoritative records the
        artifacts describe (claims, applications) are never touched.
        """
        keep = max(0, int(keep))
        try:
            total = self.count_for(agent_id, kind)
            overflow = total - keep
            if overflow <= 0:
                return []
            victims = (self.session.query(AgentArtifact.id)
                       .filter(AgentArtifact.agent_id == agent_id, AgentArtifact.kind == kind)
                       .order_by(AgentArtifact.created_date.asc(), AgentArtifact.id.asc())
                       .limit(overflow).all())
            ids = [v[0] for v in victims]
            if ids:
                (self.session.query(AgentArtifact)
                 .filter(AgentArtifact.id.in_(ids))
                 .delete(synchronize_session=False))
                self.session.commit()
            return ids
        except SQLAlchemyError as exc:
            logger.error("agent_artifacts prune failed for %s/%s: %s", agent_id, kind, exc)
            self.session.rollback()
            raise
