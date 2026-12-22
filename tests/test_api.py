"""Tests for the minimal FastAPI application foundation."""

from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import sessionmaker

import main
from data.database import get_db, init_db


def test_health_endpoint_initializes_db(
    monkeypatch: pytest.MonkeyPatch,
    test_engine: Engine,
) -> None:
    """App lifespan should invoke init_db and /health should return 200 OK."""
    called = {"init_db": False}

    def fake_init_db() -> None:
        called["init_db"] = True
        init_db(test_engine)

    monkeypatch.setattr(main, "init_db", fake_init_db)

    app = main.create_app()
    testing_session_local = sessionmaker(
        bind=test_engine,
        autocommit=False,
        autoflush=False,
        future=True,
    )

    def override_get_db() -> Generator:
        db = testing_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db

    with TestClient(app) as client:
        response = client.get("/health")

    assert called["init_db"] is True
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "app": "reseller-ai",
        "environment": "development",
    }
