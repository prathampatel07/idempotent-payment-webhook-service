"""Shared pytest fixtures using isolated temporary SQLite databases migrated via Alembic."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.db.session import create_db_engine, create_session_factory

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def build_alembic_config(database_url: str) -> Config:
    """Create an Alembic Config pointing at the project's migrations and target DB URL."""
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
    cfg.attributes["database_url"] = database_url
    return cfg


@pytest.fixture()
def temp_db_url(tmp_path: Path) -> str:
    """Return a unique temporary SQLite database URL."""
    db_file = tmp_path / "test_webhook_service.db"
    return f"sqlite:///{db_file.as_posix()}"


@pytest.fixture()
def migrated_engine(temp_db_url: str) -> Generator[Engine, None, None]:
    """Run Alembic migrations on a clean SQLite DB and yield a configured engine."""
    alembic_cfg = build_alembic_config(temp_db_url)
    command.upgrade(alembic_cfg, "head")

    settings = Settings(_env_file=None, APP_ENV="testing", DATABASE_URL=temp_db_url)
    engine = create_db_engine(settings)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def session_factory(migrated_engine: Engine) -> sessionmaker[Session]:
    """Return a session factory bound to the migrated test database."""
    return create_session_factory(migrated_engine)


@pytest.fixture()
def db_session(session_factory: sessionmaker[Session]) -> Generator[Session, None, None]:
    """Yield a SQLAlchemy session that rolls back after each test."""
    session = session_factory()
    try:
        yield session
    finally:
        session.rollback()
        session.close()
