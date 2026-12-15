"""
Database Initialization and Connection Management

This module provides database session management, connection pooling,
and initialization functions for the PHINS platform.

IMPORTANT: This module includes automatic connection recovery for production
reliability. When database connections fail, it will attempt to reconnect
automatically with exponential backoff.
"""

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, scoped_session, Session
from sqlalchemy.pool import Pool
from sqlalchemy.exc import OperationalError, DatabaseError, DisconnectionError
from typing import Optional
import logging
import os
import time
import threading
import tempfile

from .config import DatabaseConfig
from .models import Base
# Register marketplace foundation tables on the shared metadata so that
# `Base.metadata.create_all` includes them. The import is intentionally
# side-effect only.
from . import marketplace_models  # noqa: F401
# Fiduciary money tables (U2): health wallets, withdrawals, NFT, investments, BS.
from . import fiduciary_models  # noqa: F401
# Durable accounting journal (U5).
from . import accounting_models  # noqa: F401
# Customer vault bytes: uploaded documents kept in the database.
from . import vault_models  # noqa: F401

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Global engine and session factory
_engine = None
_session_factory = None
# RLock: get_session_factory() holds the lock while calling get_engine(),
# which must re-enter the same lock. A plain Lock deadlocks the process
# on the first DatabaseManager session creation in a clean runtime.
_connection_lock = threading.RLock()
_last_connection_check = 0
_connection_check_interval = 30  # seconds between health checks


def reset_connection():
    """
    Reset database connection by disposing engine and clearing session factory.
    This is used when connection errors occur to force a fresh reconnection.
    
    Thread-safe using global lock.
    """
    global _engine, _session_factory

    from database.ambient import note_connection_reset
    note_connection_reset()

    with _connection_lock:
        logger.warning("Resetting database connection...")
        
        if _session_factory:
            try:
                _session_factory.remove()
            except Exception as e:
                logger.debug(f"Session factory removal error (non-critical): {e}")
            _session_factory = None
        
        if _engine:
            try:
                _engine.dispose()
            except Exception as e:
                logger.debug(f"Engine disposal error (non-critical): {e}")
            _engine = None
        
        logger.info("Database connection reset complete")


def get_engine(force_new: bool = False):
    """
    Get or create the SQLAlchemy engine.
    
    Args:
        force_new: If True, force creation of a new engine even if one exists.
    
    Returns:
        SQLAlchemy engine instance
    """
    global _engine
    
    if force_new:
        reset_connection()
    
    if _engine is None:
        with _connection_lock:
            # Double-check after acquiring lock
            if _engine is None:
                database_url = DatabaseConfig.get_database_url()
                engine_options = DatabaseConfig.get_engine_options()
                
                logger.info(f"Initializing database: {DatabaseConfig.get_config_summary()['database_type']}")
                
                _engine = create_engine(database_url, **engine_options)
                
                # Add event listeners for connection pool monitoring
                @event.listens_for(_engine, "connect")
                def receive_connect(dbapi_conn, connection_record):
                    logger.debug("Database connection established")
                
                @event.listens_for(_engine, "checkout")
                def receive_checkout(dbapi_conn, connection_record, connection_proxy):
                    logger.debug("Database connection checked out from pool")
                
                # Handle invalidation events (connection errors)
                @event.listens_for(_engine, "invalidate")
                def receive_invalidate(dbapi_conn, connection_record, exception):
                    logger.warning(f"Database connection invalidated: {exception}")
    
    return _engine


def get_session_factory(force_new: bool = False):
    """
    Get or create the session factory.
    
    Args:
        force_new: If True, force creation of a new session factory.
    
    Returns:
        Scoped session factory
    """
    global _session_factory
    
    if force_new:
        with _connection_lock:
            if _session_factory:
                try:
                    _session_factory.remove()
                except Exception:
                    pass
                _session_factory = None
    
    if _session_factory is None:
        with _connection_lock:
            # Double-check after acquiring lock
            if _session_factory is None:
                engine = get_engine()
                _session_factory = scoped_session(
                    sessionmaker(
                        bind=engine,
                        autocommit=False,
                        autoflush=False,
                        expire_on_commit=False
                    )
                )
    return _session_factory


def get_db_session(max_retries: int = 3, retry_delay: float = 0.5) -> Session:
    """
    Get a database session with automatic retry on connection failures.
    
    This should be used in a context manager or try/finally block:
    
    session = get_db_session()
    try:
        # Use session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    
    Args:
        max_retries: Maximum number of retry attempts (default: 3)
        retry_delay: Initial delay between retries in seconds (default: 0.5)
    
    Returns:
        Database session
    
    Raises:
        Exception: If connection fails after all retries
    """
    # Inside a money unit of work every caller on this thread shares the
    # unit's session, so its writes commit or roll back with the unit.
    from database.ambient import ambient_session
    unit_session = ambient_session()
    if unit_session is not None:
        return unit_session

    last_error = None
    
    for attempt in range(max_retries):
        try:
            session_factory = get_session_factory()
            session = session_factory()
            
            # Checking a connection out is the liveness test: the pool pings it
            # (pool_pre_ping) and a dead database raises here, inside the retry
            # loop. A second "SELECT 1" on top doubled every read's round trips.
            session.connection()
            
            return session
            
        except (OperationalError, DatabaseError, DisconnectionError) as e:
            last_error = e
            logger.warning(f"Database session creation failed (attempt {attempt + 1}/{max_retries}): {e}")
            
            # Reset connection and retry
            reset_connection()
            
            if attempt < max_retries - 1:
                sleep_time = retry_delay * (2 ** attempt)  # exponential backoff
                logger.info(f"Retrying in {sleep_time:.1f}s...")
                time.sleep(sleep_time)
        except Exception as e:
            # Non-connection errors - don't retry
            logger.error(f"Unexpected error getting database session: {e}")
            raise
    
    logger.error(f"Failed to get database session after {max_retries} attempts")
    raise last_error or Exception("Failed to establish database connection")


# Static migration definitions applied by ``upgrade_schema``. Kept at module
# scope so ``_schema_fingerprint`` can fold them into the skip-gate hash; their
# effects are not reflected in the ORM metadata, so changes here must still
# re-trigger the DDL sync.
# New columns to add (table_name, column_name, column_type, default).
_UPGRADE_NEW_COLUMNS = [
    # Claim extended fields
    ('claims', 'incident_date', 'VARCHAR(50)', None),
    ('claims', 'provider', 'VARCHAR(200)', None),
    ('claims', 'payment_destination', 'VARCHAR(50)', "'health_wallet'"),
    ('claims', 'bank_details', 'TEXT', None),
    ('claims', 'files_metadata', 'TEXT', None),
    ('claims', 'files_count', 'INTEGER', '0'),
    ('claims', 'nft_token_id', 'VARCHAR(100)', None),
    ('claims', 'ledger_tx_id', 'VARCHAR(100)', None),
    ('claims', 'approved_by', 'VARCHAR(100)', None),
    ('claims', 'approval_notes', 'TEXT', None),
    ('claims', 'rejected_by', 'VARCHAR(100)', None),
    ('claims', 'processed_by', 'VARCHAR(100)', None),
    ('claims', 'payment_method', 'VARCHAR(50)', None),
    ('claims', 'payment_reference', 'VARCHAR(100)', None),
    ('claims', 'paid_amount', 'FLOAT', None),
    # Supplier invitation code reference
    ('suppliers', 'invitation_code', 'VARCHAR(100)', None),
    # Supplier offer media gallery (JSON list of media items)
    ('supplier_offers', 'media', 'TEXT', None),
    # Agent ecosystem: referring agent linkage
    ('customers', 'referring_agent_id', 'VARCHAR(50)', None),
    ('suppliers', 'referring_agent_id', 'VARCHAR(50)', None),
    # Customer identity master: nationality + encrypted personal ID (+ hash/last4).
    ('customers', 'nationality', 'VARCHAR(2)', None),
    ('customers', 'national_id_hash', 'VARCHAR(64)', None),
    ('customers', 'national_id_last4', 'VARCHAR(4)', None),
    ('customers', 'national_id_encrypted', 'TEXT', None),
    ('customers', 'identity_captured_at', 'VARCHAR(40)', None),
    ('customers', 'identity_source', 'VARCHAR(30)', None),
    ('customers', 'identity_history', 'TEXT', None),
    # PhinSafe and later endorsements, keyed by product id.
    ('policies', 'riders', 'TEXT', None),
    # Issued kernel decomposition, sealed JSON. Without it a stored policy
    # loses its risk / savings / loading pins and every premium books as risk.
    ('policies', 'kernel_pin', 'TEXT', None),
    # U13 multi-entity / binder tenancy — historical rows default to platform.
    ('policies', 'binder_id', 'VARCHAR(80)', "'PHINS-DEFAULT'"),
    ('policies', 'entity_id', 'VARCHAR(80)', "'PHINS-PLATFORM'"),
    # Agent ecosystem §C: per-renewal period + payout sweep on commissions.
    ('agent_commissions', 'period', 'VARCHAR(40)', "''"),
    ('agent_commissions', 'payout_id', 'VARCHAR(80)', None),
    ('agent_commissions', 'paid_at', 'VARCHAR(100)', None),
    # Chat "Phin" senior-review referral fields on underwriting applications
    # (rows opened without a policy by the chat ADL/eligibility bridge).
    ('underwriting_applications', 'customer_phone', 'VARCHAR(50)', None),
    ('underwriting_applications', 'source', 'VARCHAR(50)', None),
    ('underwriting_applications', 'recommendation_type', 'VARCHAR(50)', None),
    ('underwriting_applications', 'referral_reason', 'TEXT', None),
    ('underwriting_applications', 'chat_application_id', 'VARCHAR(50)', None),
    ('underwriting_applications', 'adl_level', 'INTEGER', None),
    ('underwriting_applications', 'monthly_premium', 'FLOAT', None),
    # Async document-processing queue fields (document intelligence pipeline).
    ('document_processing_jobs', 'attempts', 'INTEGER', '0'),
    ('document_processing_jobs', 'max_attempts', 'INTEGER', '3'),
    ('document_processing_jobs', 'next_retry_at', 'TIMESTAMP', None),
    ('document_processing_jobs', 'priority', 'INTEGER', '100'),
    ('document_processing_jobs', 'idempotency_key', 'VARCHAR(200)', None),
    ('document_processing_jobs', 'worker_id', 'VARCHAR(100)', None),
    # Generalized agent job queue (A3): non-document subjects + submitter scope.
    ('document_processing_jobs', 'subject_type', 'VARCHAR(50)', None),
    ('document_processing_jobs', 'subject_id', 'VARCHAR(120)', None),
    ('document_processing_jobs', 'submitted_by', 'VARCHAR(100)', None),
    # External-call gateway (agent attribution + budget refusals) on AI usage rows.
    ('ai_usage_records', 'agent_id', 'VARCHAR(80)', None),
    ('ai_usage_records', 'blocked', 'BOOLEAN', 'FALSE'),
    ('referral_rewards', 'settlement_id', 'VARCHAR(80)', None),
    ('referral_rewards', 'hold_months', 'INTEGER', '0'),
    ('referral_rewards', 'release_at', 'VARCHAR(40)', None),
    # Professional inquiry lives on the same request row. The raw link token is not stored.
    ('professional_requests', 'inquiry_json', 'TEXT', None),
    # U3 dual-path overlay: non-column keys sealed beside the row so
    # DatabaseDict matches the in-memory dict shape under USE_DATABASE=true.
    ('customers', 'extra', 'TEXT', None),
    ('policies', 'extra', 'TEXT', None),
    ('claims', 'extra', 'TEXT', None),
    ('underwriting_applications', 'extra', 'TEXT', None),
    ('bills', 'extra', 'TEXT', None),
    # Supplier admin payout seal — blank+completed must not re-queue after pay.
    ('supplier_orders', 'settlement_status', 'VARCHAR(50)', None),
    ('supplier_orders', 'settled_at', 'VARCHAR(40)', None),
    ('supplier_orders', 'settled_by', 'VARCHAR(100)', None),
]
# Columns whose declared type must be widened on existing databases
# (table_name, column_name, new_type).
_UPGRADE_COLUMN_WIDENING = [
    ('sessions', 'token', 'VARCHAR(512)'),
]
# Indexes to add on existing tables (table_name, index_name, columns, unique).
# create_all() only builds indexes for brand-new tables, so an index declared
# on a model after the table shipped has to be created here.
_UPGRADE_NEW_INDEXES = [
    # One person, one customer: (nationality, national_id_hash) unique. NULLs
    # are distinct on both SQLite and PostgreSQL, so customers without an
    # identity yet do not collide.
    ('customers', 'ux_customers_identity', ('nationality', 'national_id_hash'), True),
    # U13 binder / entity tenancy filters on policies.
    ('policies', 'ix_policies_binder_id', ('binder_id',), False),
    ('policies', 'ix_policies_entity_id', ('entity_id',), False),
]
# Columns that were NOT NULL and are now nullable (table_name, column_name).
# PostgreSQL: ``ALTER COLUMN ... DROP NOT NULL``. SQLite cannot alter a
# column, so the table is rebuilt from the ORM definition inside one
# transaction (see ``_sqlite_rebuild_table``).
_UPGRADE_NULLABLE_COLUMNS = [
    ('document_processing_jobs', 'document_id'),
]


def _schema_fingerprint() -> str:
    """Deterministic fingerprint of the declared SQLAlchemy schema.

    Derived from every table's name and column names, so any model change
    (new table, new column, renamed column) yields a new fingerprint. It also
    folds in the ``upgrade_schema`` migration definitions (added columns and
    column widenings), whose effects are not reflected in the ORM metadata, so
    that changing those lists re-triggers the DDL sync rather than being masked
    by a matching model fingerprint. Used to skip the per-table reflection
    queries of ``create_all`` + ``upgrade_schema`` on boots where the schema is
    already in sync.
    """
    import hashlib

    parts = []
    for table in sorted(Base.metadata.tables.values(), key=lambda t: t.name):
        columns = ",".join(sorted(column.name for column in table.columns))
        parts.append(f"{table.name}({columns})")
    parts.append("new_columns=" + ";".join(
        f"{t}.{c}:{ct}:{d}" for t, c, ct, d in _UPGRADE_NEW_COLUMNS
    ))
    parts.append("column_widening=" + ";".join(
        f"{t}.{c}:{nt}" for t, c, nt in _UPGRADE_COLUMN_WIDENING
    ))
    parts.append("new_indexes=" + ";".join(
        f"{t}.{n}:{','.join(cols)}:{int(u)}" for t, n, cols, u in _UPGRADE_NEW_INDEXES
    ))
    parts.append("nullable=" + ";".join(
        f"{t}.{c}" for t, c in _UPGRADE_NULLABLE_COLUMNS
    ))
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _read_schema_marker(engine) -> Optional[str]:
    """Read the stored schema fingerprint (None when absent/unreadable)."""
    from sqlalchemy import text

    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT fingerprint FROM schema_sync_state WHERE id = 1")
            ).fetchone()
            return row[0] if row else None
    except Exception:
        # Missing marker table (first boot / pre-marker database) or any
        # read failure simply means "no marker": run the full DDL sync.
        return None


def _write_schema_marker(engine, fingerprint: str) -> None:
    """Persist the schema fingerprint after a successful DDL sync."""
    from sqlalchemy import text

    try:
        with engine.connect() as conn:
            conn.execute(text(
                "CREATE TABLE IF NOT EXISTS schema_sync_state ("
                "id INTEGER PRIMARY KEY, "
                "fingerprint VARCHAR(64) NOT NULL, "
                "applied_at TIMESTAMP)"
            ))
            updated = conn.execute(
                text(
                    "UPDATE schema_sync_state "
                    "SET fingerprint = :fp, applied_at = CURRENT_TIMESTAMP "
                    "WHERE id = 1"
                ),
                {"fp": fingerprint},
            )
            if updated.rowcount == 0:
                conn.execute(
                    text(
                        "INSERT INTO schema_sync_state (id, fingerprint, applied_at) "
                        "VALUES (1, :fp, CURRENT_TIMESTAMP)"
                    ),
                    {"fp": fingerprint},
                )
            conn.commit()
    except Exception as exc:
        # Non-fatal: without a marker the next boot just re-runs the
        # idempotent DDL sync.
        logger.debug(f"Could not persist schema sync marker: {exc}")


def init_database(drop_existing: bool = False):
    """
    Initialize the database schema.
    
    Args:
        drop_existing: If True, drop all existing tables before creating (USE WITH CAUTION)
    """
    # In pytest/CI we want deterministic, isolated DB state.
    # Many tests call init_database() multiple times and reuse the same SQLITE_PATH.
    try:
        phins_test_mode = str(os.environ.get('PHINS_TEST_MODE', '')).lower() in ('1', 'true', 'yes', 'y')
        if (not drop_existing) and phins_test_mode and DatabaseConfig.is_sqlite():
            sqlite_path = os.environ.get('SQLITE_PATH', '')
            if sqlite_path.startswith(f"{tempfile.gettempdir()}/"):
                drop_existing = True
    except Exception:
        pass

    engine = get_engine()

    # Fast path: when the stored schema fingerprint matches the declared
    # models, the previous successful DDL sync already created every table
    # and column — skip create_all (one reflection query per table) and
    # upgrade_schema (full table/column inspection) and boot with a single
    # SELECT instead. Any model change produces a new fingerprint and the
    # full sync runs again. PHINS_FORCE_SCHEMA_SYNC=true bypasses the marker.
    force_sync = str(os.environ.get('PHINS_FORCE_SCHEMA_SYNC', '')).lower() in ('1', 'true', 'yes', 'y')
    fingerprint = _schema_fingerprint()
    if not drop_existing and not force_sync:
        if _read_schema_marker(engine) == fingerprint:
            logger.info("Database schema up to date (fingerprint match); skipping DDL sync")
            return

    if drop_existing:
        logger.warning("Dropping all existing database tables!")
        Base.metadata.drop_all(engine)
        # The marker table is not part of Base.metadata; drop it explicitly so
        # a wiped database never reports a stale fingerprint match.
        try:
            from sqlalchemy import text
            with engine.connect() as conn:
                conn.execute(text("DROP TABLE IF EXISTS schema_sync_state"))
                conn.commit()
        except Exception:
            pass
    
    logger.info("Creating database tables...")
    Base.metadata.create_all(engine)
    logger.info("Database tables created successfully")
    
    # Upgrade schema to add any new columns. Only persist the fingerprint
    # marker when every migration step succeeded; otherwise the next boot must
    # re-run the DDL sync so transient failures get another chance.
    if upgrade_schema(engine):
        _write_schema_marker(engine, fingerprint)
    else:
        logger.warning(
            "Schema upgrade had failures; not persisting schema sync marker "
            "so the DDL sync retries on next boot"
        )


def upgrade_schema(engine=None) -> bool:
    """
    Add missing columns to existing tables.
    This handles schema migrations for new columns added to models.

    Returns:
        True if every applicable migration step succeeded (or was already
        applied); False if any step failed. Callers use this to decide whether
        the schema sync marker may be persisted.
    """
    if engine is None:
        engine = get_engine()
    
    from sqlalchemy import inspect, text
    
    inspector = inspect(engine)
    
    # Define new columns to add (table_name, column_name, column_type, default)
    new_columns = _UPGRADE_NEW_COLUMNS

    all_succeeded = True

    with engine.connect() as conn:
        for table_name, column_name, column_type, default in new_columns:
            # Check if table exists
            if table_name not in inspector.get_table_names():
                continue
                
            # Check if column already exists
            columns = [col['name'] for col in inspector.get_columns(table_name)]
            if column_name in columns:
                continue
            
            # Add the new column
            try:
                default_clause = f" DEFAULT {default}" if default else ""
                sql = f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}{default_clause}"
                conn.execute(text(sql))
                conn.commit()
                logger.info(f"Added column {column_name} to {table_name}")
            except Exception as e:
                all_succeeded = False
                logger.warning(f"Could not add column {column_name} to {table_name}: {e}")

        # Widen columns that were originally defined too narrow.
        # The sessions.token column was VARCHAR(100) but JWT tokens are ~220 chars.
        # Note: SQLite does not support ALTER COLUMN TYPE, but it also does not
        # enforce VARCHAR lengths, so this migration only matters on PostgreSQL.
        column_widening = _UPGRADE_COLUMN_WIDENING
        is_sqlite = str(engine.url).startswith('sqlite')
        if not is_sqlite:
            for table_name, column_name, new_type in column_widening:
                if table_name not in inspector.get_table_names():
                    continue
                try:
                    sql = f"ALTER TABLE {table_name} ALTER COLUMN {column_name} TYPE {new_type}"
                    conn.execute(text(sql))
                    conn.commit()
                    logger.info(f"Widened {table_name}.{column_name} to {new_type}")
                except Exception as e:
                    if 'already' in str(e).lower() or 'nothing to alter' in str(e).lower():
                        pass
                    else:
                        all_succeeded = False
                        logger.debug(f"Column widen {table_name}.{column_name}: {e}")

        # Indexes declared on models after their table shipped.
        for table_name, index_name, index_columns, unique in _UPGRADE_NEW_INDEXES:
            if table_name not in inspector.get_table_names():
                continue
            existing_columns = {c['name'] for c in inspector.get_columns(table_name)}
            if not set(index_columns) <= existing_columns:
                # Column add failed above; that step already flagged the failure.
                continue
            try:
                if any(ix.get('name') == index_name for ix in inspector.get_indexes(table_name)):
                    continue
            except Exception:
                pass
            try:
                unique_sql = "UNIQUE " if unique else ""
                conn.execute(text(
                    f"CREATE {unique_sql}INDEX IF NOT EXISTS {index_name} "
                    f"ON {table_name} ({', '.join(index_columns)})"
                ))
                conn.commit()
                logger.info(f"Created index {index_name} on {table_name}")
            except Exception as e:
                all_succeeded = False
                logger.warning(f"Could not create index {index_name} on {table_name}: {e}")

        # Relax NOT NULL on columns that became optional.
        for table_name, column_name in _UPGRADE_NULLABLE_COLUMNS:
            if table_name not in inspector.get_table_names():
                continue
            current = {c['name']: c for c in inspector.get_columns(table_name)}
            column = current.get(column_name)
            if column is None or column.get('nullable', True):
                continue
            try:
                if is_sqlite:
                    _sqlite_rebuild_table(engine, table_name)
                else:
                    conn.execute(text(
                        f"ALTER TABLE {table_name} ALTER COLUMN {column_name} DROP NOT NULL"
                    ))
                    conn.commit()
                logger.info(f"Made {table_name}.{column_name} nullable")
            except Exception as e:
                all_succeeded = False
                logger.warning(f"Could not make {table_name}.{column_name} nullable: {e}")

    return all_succeeded


def _sqlite_rebuild_table(engine, table_name: str) -> None:
    """Rebuild a SQLite table from its ORM definition, preserving every row.

    SQLite has no ``ALTER COLUMN``, so relaxing a NOT NULL constraint needs the
    documented rebuild: create the new shape under a temporary name, copy the
    rows column-by-column, drop the old table, rename, recreate the indexes.
    Everything after the temporary table is created runs in a single explicit
    transaction and the copied row count is verified before the old table is
    dropped, so a failure at any point leaves the original table untouched.

    Fails closed (raises, no rebuild) when the live table holds a column the
    ORM no longer declares: the rebuild would silently discard that data.
    """
    from sqlalchemy import MetaData, inspect, text
    from sqlalchemy.schema import CreateIndex, CreateTable

    table = Base.metadata.tables[table_name]
    inspector = inspect(engine)
    live_columns = [c['name'] for c in inspector.get_columns(table_name)]
    declared = {c.name for c in table.columns}
    unknown = [c for c in live_columns if c not in declared]
    if unknown:
        raise RuntimeError(
            f"refusing to rebuild {table_name}: live columns {unknown} are not "
            f"declared by the model and would be lost"
        )
    common = ", ".join(live_columns)
    tmp_name = f"{table_name}__rebuild_tmp"
    scratch = MetaData()
    # Foreign keys compile only when their target table is in the same
    # MetaData; copy the referenced tables (definition only, never created).
    for fk in table.foreign_keys:
        fk.column.table.to_metadata(scratch)
    tmp_table = table.to_metadata(scratch, name=tmp_name)

    with engine.connect() as conn:
        conn.exec_driver_sql(f"DROP TABLE IF EXISTS {tmp_name}")
        # CreateTable emits the bare table (no indexes), so index names cannot
        # collide with the live table's while both exist.
        conn.execute(CreateTable(tmp_table))
        conn.exec_driver_sql("BEGIN")
        try:
            conn.exec_driver_sql(
                f"INSERT INTO {tmp_name} ({common}) SELECT {common} FROM {table_name}"
            )
            before = conn.exec_driver_sql(f"SELECT COUNT(*) FROM {table_name}").scalar()
            after = conn.exec_driver_sql(f"SELECT COUNT(*) FROM {tmp_name}").scalar()
            if before != after:
                raise RuntimeError(
                    f"row count mismatch rebuilding {table_name}: {before} -> {after}"
                )
            conn.exec_driver_sql(f"DROP TABLE {table_name}")
            conn.exec_driver_sql(f"ALTER TABLE {tmp_name} RENAME TO {table_name}")
            for index in table.indexes:
                conn.execute(CreateIndex(index))
            conn.exec_driver_sql("COMMIT")
        except Exception:
            conn.exec_driver_sql("ROLLBACK")
            conn.exec_driver_sql(f"DROP TABLE IF EXISTS {tmp_name}")
            raise
        finally:
            # Release SQLAlchemy's own (driver-level no-op) transaction so the
            # pooled connection is returned clean.
            try:
                conn.rollback()
            except Exception:
                pass


def close_database():
    """Close database connections and clean up resources"""
    global _engine, _session_factory
    
    if _session_factory:
        _session_factory.remove()
        _session_factory = None
        logger.info("Database session factory closed")
    
    if _engine:
        _engine.dispose()
        _engine = None
        logger.info("Database engine disposed")


def check_database_connection(retry_on_failure: bool = True) -> bool:
    """
    Check if database connection is working.
    
    Args:
        retry_on_failure: If True, attempt to reset and reconnect on failure
    
    Returns:
        True if connection is successful, False otherwise
    """
    global _last_connection_check
    
    try:
        from sqlalchemy import text
        engine = get_engine()
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        _last_connection_check = time.time()
        logger.debug("Database connection check: OK")
        return True
    except Exception as e:
        logger.error(f"Database connection check failed: {e}")
        
        if retry_on_failure:
            logger.info("Attempting to reconnect...")
            try:
                reset_connection()
                engine = get_engine(force_new=True)
                with engine.connect() as conn:
                    conn.execute(text("SELECT 1"))
                _last_connection_check = time.time()
                logger.info("Database reconnection successful!")
                return True
            except Exception as retry_error:
                logger.error(f"Database reconnection failed: {retry_error}")
        
        return False


def ensure_connection_healthy() -> bool:
    """
    Ensure database connection is healthy, reconnecting if necessary.
    This is a lightweight check that uses cached status when possible.
    
    Returns:
        True if connection is healthy, False otherwise
    """
    global _last_connection_check
    
    current_time = time.time()
    
    # Skip check if recently verified
    if current_time - _last_connection_check < _connection_check_interval:
        return True
    
    return check_database_connection(retry_on_failure=True)


def get_database_info() -> dict:
    """Get information about the current database configuration"""
    config_summary = DatabaseConfig.get_config_summary()
    
    connection_ok = False
    connection_error = None
    
    try:
        from sqlalchemy import text
        engine = get_engine()
        with engine.connect() as conn:
            result = conn.execute(text("SELECT 1"))
            connection_ok = result.fetchone() is not None
    except Exception as e:
        connection_ok = False
        connection_error = str(e)
    
    return {
        **config_summary,
        'connection_ok': connection_ok,
        'connection_error': connection_error,
        'engine_initialized': _engine is not None,
        'session_factory_initialized': _session_factory is not None,
        'last_connection_check': _last_connection_check
    }


# Export public interface
__all__ = [
    'get_engine',
    'get_session_factory',
    'get_db_session',
    'init_database',
    'upgrade_schema',
    'close_database',
    'reset_connection',
    'check_database_connection',
    'ensure_connection_healthy',
    'get_database_info',
    'Base'
]
