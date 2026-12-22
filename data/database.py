"""SQLite database engine, session factory, and initialization helpers."""

from collections.abc import Generator
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from config import get_settings
from models import Base

settings = get_settings()


def _is_sqlite(url: str) -> bool:
    return url.startswith("sqlite")


def _ensure_sqlite_dir(url: str) -> None:
    """Create the parent directory for a file-backed SQLite database URL."""
    if not _is_sqlite(url) or ":memory:" in url:
        return
    # Strip scheme: sqlite:///relative/path.db or sqlite:////abs/path.db
    prefix = "sqlite:///"
    if url.startswith(prefix):
        db_path = url[len(prefix) :]
        if db_path and not db_path.startswith("file:"):
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)


def _create_engine(database_url: str) -> Engine:
    _ensure_sqlite_dir(database_url)
    connect_args = {"check_same_thread": False} if _is_sqlite(database_url) else {}
    return create_engine(database_url, connect_args=connect_args, future=True)


@event.listens_for(Engine, "connect")
def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
    """Enforce foreign-key constraints on every SQLite connection."""
    module_name = type(dbapi_connection).__module__
    if "sqlite" in module_name:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


engine = _create_engine(settings.database_url)
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False, future=True)


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency yielding a database session per request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db(target_engine: Engine | None = None) -> None:
    """Create all registered SQLAlchemy tables if they do not exist."""
    Base.metadata.create_all(bind=target_engine or engine)
