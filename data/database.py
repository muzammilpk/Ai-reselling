"""SQLite database engine, session factory, and initialization helpers."""

from collections.abc import Generator
from pathlib import Path

from sqlalchemy import Engine, create_engine, event, inspect, text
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


_COLUMN_MIGRATIONS: dict[str, tuple[tuple[str, str], ...]] = {
    "products": (
        ("image_url", "VARCHAR(500)"),
        ("return_policy", "VARCHAR(255)"),
        ("margin_inr", "NUMERIC(10, 2)"),
        ("margin_percent", "FLOAT"),
        ("estimated_delivery_days", "INTEGER"),
    ),
    "content_posts": (
        ("language", "VARCHAR(20)"),
        ("ab_group_id", "VARCHAR(64)"),
        ("variant_label", "VARCHAR(16)"),
        ("variant_angle", "VARCHAR(64)"),
        ("body_json", "TEXT"),
        ("clicks", "INTEGER NOT NULL DEFAULT 0"),
        ("chats", "INTEGER NOT NULL DEFAULT 0"),
        ("orders", "INTEGER NOT NULL DEFAULT 0"),
        ("response_score", "FLOAT NOT NULL DEFAULT 0"),
        ("is_winner", "BOOLEAN NOT NULL DEFAULT 0"),
    ),
    "orders": (
        ("variant_size", "VARCHAR(64)"),
        ("payment_fee_inr", "NUMERIC(10, 2) NOT NULL DEFAULT 0"),
        ("cod_handling_cost_inr", "NUMERIC(10, 2) NOT NULL DEFAULT 0"),
        ("ad_cost_inr", "NUMERIC(10, 2) NOT NULL DEFAULT 0"),
        ("customer_payment_inr", "NUMERIC(12, 2)"),
    ),
    "returns": (
        ("loss_bearer", "VARCHAR(32) NOT NULL DEFAULT 'seller'"),
        ("seller_loss_share_pct", "FLOAT NOT NULL DEFAULT 100.0"),
    ),
    "ad_campaigns": (
        ("audience_type", "VARCHAR(32)"),
        ("requires_approval", "BOOLEAN NOT NULL DEFAULT 0"),
        ("approved_at", "DATETIME"),
        ("creatives_json", "TEXT"),
    ),
}


def _apply_sqlite_column_migrations(target_engine: Engine) -> None:
    """Add newly introduced columns to existing SQLite tables safely."""
    if not _is_sqlite(str(target_engine.url)):
        return
    inspector = inspect(target_engine)
    existing_tables = set(inspector.get_table_names())
    statements: list[str] = []
    for table_name, columns in _COLUMN_MIGRATIONS.items():
        if table_name not in existing_tables:
            continue
        existing_cols = {col["name"] for col in inspector.get_columns(table_name)}
        for col_name, col_ddl in columns:
            if col_name not in existing_cols:
                statements.append(
                    f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_ddl}"
                )
    if not statements:
        return
    with target_engine.begin() as conn:
        for stmt in statements:
            conn.execute(text(stmt))


def init_db(target_engine: Engine | None = None) -> None:
    """Create all registered SQLAlchemy tables and apply lightweight SQLite migrations."""
    active_engine = target_engine or engine
    Base.metadata.create_all(bind=active_engine)
    _apply_sqlite_column_migrations(active_engine)
