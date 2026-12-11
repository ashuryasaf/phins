"""
Base Repository Class

Provides common CRUD operations for all repositories.

NOTE: Repository methods that modify data (create, update, delete) automatically
commit transactions. When using repositories within a larger transaction context,
it's recommended to use the DatabaseManager's session_scope() context manager
to ensure proper transaction boundaries.

Example:
    with DatabaseManager() as db:
        # Multiple operations in one transaction
        customer = db.customers.create(...)
        policy = db.policies.create(...)
        # All committed together at context exit
"""

from typing import TypeVar, Generic, Iterable, List, Optional, Dict, Any
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError
import logging

from database.ambient import note_read_failure, note_write_failure

T = TypeVar('T')

logger = logging.getLogger(__name__)


class BaseRepository(Generic[T]):
    """Base repository with common CRUD operations"""
    
    def __init__(self, model_class: type, session: Session):
        """
        Initialize repository.
        
        Args:
            model_class: SQLAlchemy model class
            session: Database session
        """
        self.model_class = model_class
        self.session = session
    
    def create(self, **kwargs) -> Optional[T]:
        """
        Create a new record.
        
        Args:
            **kwargs: Field values for the new record
        
        Returns:
            Created model instance or None if failed
        """
        try:
            # Filter out unknown fields for forward/backward compatibility.
            # This lets older in-memory dict payloads be written to the DB safely.
            try:
                allowed = {c.name for c in self.model_class.__table__.columns}  # type: ignore[attr-defined]
                kwargs = {k: v for k, v in kwargs.items() if k in allowed}
            except Exception:
                # If model metadata is unavailable for any reason, fall back to raw kwargs.
                pass

            instance = self.model_class(**kwargs)
            self.session.add(instance)
            self.session.commit()
            self.session.refresh(instance)
            # DEBUG (not INFO): row-level create/update logging floods
            # deployment logs — one line per row on every seed/hydration pass.
            logger.debug(f"Created {self.model_class.__name__}: {kwargs.get('id', 'N/A')}")
            return instance
        except (SQLAlchemyError, TypeError, ValueError) as e:
            logger.error(f"Error creating {self.model_class.__name__}: {e}")
            self.session.rollback()
            note_write_failure(f"{self.model_class.__name__} write failed", self.session)
            return None
    
    def get_by_id(self, id_value: Any) -> Optional[T]:
        """
        Get a record by its primary key.
        
        Args:
            id_value: Primary key value
        
        Returns:
            Model instance or None if not found
        """
        if id_value is None:
            return None
        try:
            return self.session.get(self.model_class, id_value)
        except SQLAlchemyError as e:
            logger.error(f"Error fetching {self.model_class.__name__} by id {id_value}: {e}")
            # "Not found" here is an error, not an answer: a money unit that
            # went on from it would decide on a row it never read.
            note_read_failure(f"{self.model_class.__name__} read failed", self.session)
            return None
    
    def get_many_by_id(self, id_values: Iterable[Any], chunk_size: int = 500) -> List[T]:
        """
        Get the records whose primary key is in ``id_values``.

        One ``IN`` query per ``chunk_size`` keys, so a caller that needs N
        rows does not pay N round trips. Missing keys are simply absent.
        Composite primary keys fall back to one lookup per key.
        """
        wanted = list(dict.fromkeys(v for v in id_values if v is not None))
        if not wanted:
            return []
        pk_columns = list(sa_inspect(self.model_class).primary_key)
        # A repository that defines its own ``get_by_id`` decides what a key
        # means; the batch must not answer differently from it.
        own_lookup = type(self).get_by_id is not BaseRepository.get_by_id
        if own_lookup or len(pk_columns) != 1:
            return [row for row in (self.get_by_id(v) for v in wanted) if row is not None]
        pk_attr = getattr(self.model_class, pk_columns[0].key)
        found: List[T] = []
        try:
            for start in range(0, len(wanted), max(1, int(chunk_size))):
                chunk = wanted[start:start + max(1, int(chunk_size))]
                found.extend(
                    self.session.query(self.model_class).filter(pk_attr.in_(chunk)).all()
                )
            return found
        except SQLAlchemyError as e:
            logger.error(f"Error fetching {self.model_class.__name__} by ids: {e}")
            self.session.rollback()
            # Raised, not answered as "none found": the caller knows the
            # read failed and may read again, so a unit is not marked here.
            raise

    def get_all(self, limit: Optional[int] = None, offset: int = 0) -> List[T]:
        """
        Get all records with optional pagination.
        
        Args:
            limit: Maximum number of records to return
            offset: Number of records to skip
        
        Returns:
            List of model instances
        """
        try:
            query = self.session.query(self.model_class)
            if offset:
                query = query.offset(offset)
            if limit:
                query = query.limit(limit)
            return query.all()
        except SQLAlchemyError as e:
            logger.error(f"Error fetching all {self.model_class.__name__}: {e}")
            note_read_failure(f"{self.model_class.__name__} read failed", self.session)
            return []
    
    def update(self, id_value: Any, **kwargs) -> Optional[T]:
        """
        Update a record by its primary key.
        
        Args:
            id_value: Primary key value
            **kwargs: Fields to update
        
        Returns:
            Updated model instance or None if not found
        """
        try:
            instance = self.get_by_id(id_value)
            if instance:
                for key, value in kwargs.items():
                    if hasattr(instance, key):
                        setattr(instance, key, value)
                self.session.commit()
                self.session.refresh(instance)
                logger.debug(f"Updated {self.model_class.__name__}: {id_value}")
                return instance
            return None
        except SQLAlchemyError as e:
            logger.error(f"Error updating {self.model_class.__name__} {id_value}: {e}")
            self.session.rollback()
            note_write_failure(f"{self.model_class.__name__} write failed", self.session)
            return None
    
    def delete(self, id_value: Any) -> bool:
        """
        Delete a record by its primary key.
        
        Args:
            id_value: Primary key value
        
        Returns:
            True if deleted, False otherwise
        """
        try:
            instance = self.get_by_id(id_value)
            if instance:
                self.session.delete(instance)
                self.session.commit()
                logger.info(f"Deleted {self.model_class.__name__}: {id_value}")
                return True
            return False
        except SQLAlchemyError as e:
            logger.error(f"Error deleting {self.model_class.__name__} {id_value}: {e}")
            self.session.rollback()
            note_write_failure(f"{self.model_class.__name__} write failed", self.session)
            return False
    
    def count(self) -> int:
        """
        Count total records.
        
        Returns:
            Total number of records
        """
        try:
            return self.session.query(self.model_class).count()
        except SQLAlchemyError as e:
            logger.error(f"Error counting {self.model_class.__name__}: {e}")
            note_read_failure(f"{self.model_class.__name__} read failed", self.session)
            return 0
    
    def exists(self, id_value: Any) -> bool:
        """
        Check if a record exists.
        
        Args:
            id_value: Primary key value
        
        Returns:
            True if exists, False otherwise
        """
        try:
            # Use primary-key get to support non-"id" PKs (e.g. users.username, sessions.token).
            return self.get_by_id(id_value) is not None
        except SQLAlchemyError as e:
            logger.error(f"Error checking existence of {self.model_class.__name__} {id_value}: {e}")
            note_read_failure(f"{self.model_class.__name__} read failed", self.session)
            return False
    
    def filter_by(self, **kwargs) -> List[T]:
        """
        Filter records by field values.
        
        Args:
            **kwargs: Field filters
        
        Returns:
            List of matching model instances
        """
        try:
            return self.session.query(self.model_class).filter_by(**kwargs).all()
        except SQLAlchemyError as e:
            logger.error(f"Error filtering {self.model_class.__name__}: {e}")
            note_read_failure(f"{self.model_class.__name__} read failed", self.session)
            return []
    
    def find_one_by(self, **kwargs) -> Optional[T]:
        """
        Find a single record by field values.
        
        Args:
            **kwargs: Field filters
        
        Returns:
            Model instance or None if not found
        """
        try:
            return self.session.query(self.model_class).filter_by(**kwargs).first()
        except SQLAlchemyError as e:
            logger.error(f"Error finding {self.model_class.__name__}: {e}")
            note_read_failure(f"{self.model_class.__name__} read failed", self.session)
            return None
