"""Shared pytest fixtures for reseller-ai."""

from collections.abc import Generator

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from data.database import _create_engine, init_db


@pytest.fixture()
def test_engine() -> Generator[Engine, None, None]:
    """Provide an isolated in-memory SQLite engine with all tables created."""
    engine = _create_engine("sqlite:///:memory:")
    # Recreate with StaticPool so all connections share the same in-memory DB.
    from sqlalchemy import create_engine

    engine.dispose()
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    init_db(engine)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def db_session(test_engine: Engine) -> Generator[Session, None, None]:
    """Provide a database session bound to the isolated test engine."""
    testing_session_local = sessionmaker(
        bind=test_engine,
        autocommit=False,
        autoflush=False,
        future=True,
    )
    session = testing_session_local()
    try:
        yield session
    finally:
        session.close()
