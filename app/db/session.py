"""Database engine factory and explicit transaction boundary helpers."""

from __future__ import annotations

from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import Settings, get_settings


def _is_in_memory_sqlite(database_url: str) -> bool:
    url = make_url(database_url)
    return url.get_backend_name() == "sqlite" and (url.database in {None, "", ":memory:"})


def _ensure_sqlite_parent_dir(database_url: str) -> None:
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite":
        return
    if url.database and url.database != ":memory:":
        Path(url.database).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)


def create_db_engine(settings: Settings | None = None, *, database_url: str | None = None) -> Engine:
    """Create a configured SQLAlchemy engine for SQLite or PostgreSQL."""
    cfg = settings or get_settings()
    target_url = database_url or cfg.DATABASE_URL
    if not target_url:
        raise ValueError("A valid database_url must be provided.")

    url = make_url(target_url)
    backend = url.get_backend_name()
    engine_kwargs: dict[str, Any] = {
        "echo": cfg.DB_ECHO,
        "future": True,
    }

    if backend == "sqlite":
        _ensure_sqlite_parent_dir(target_url)
        connect_args: dict[str, Any] = {
            "check_same_thread": False,
            "timeout": float(cfg.DB_CONNECT_TIMEOUT_SECONDS),
        }
        engine_kwargs["connect_args"] = connect_args
        if _is_in_memory_sqlite(target_url):
            engine_kwargs["poolclass"] = StaticPool
    else:
        engine_kwargs["pool_pre_ping"] = True
        engine_kwargs["pool_size"] = cfg.DB_POOL_SIZE
        engine_kwargs["max_overflow"] = cfg.DB_MAX_OVERFLOW
        engine_kwargs["connect_args"] = {
            "connect_timeout": cfg.DB_CONNECT_TIMEOUT_SECONDS,
        }

    engine = create_engine(target_url, **engine_kwargs)

    if backend == "sqlite":
        @event.listens_for(engine, "connect")
        def _configure_sqlite_connection(dbapi_connection: Any, _connection_record: Any) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=ON;")
                cursor.execute(f"PRAGMA busy_timeout={cfg.DB_CONNECT_TIMEOUT_SECONDS * 1000};")
            finally:
                cursor.close()

        if not _is_in_memory_sqlite(target_url):
            with engine.begin() as conn:
                conn.exec_driver_sql("PRAGMA journal_mode=WAL;")

    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a session factory with explicit commit and no post-commit expiration traps."""
    return sessionmaker(
        bind=engine,
        class_=Session,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )


@contextmanager
def session_scope(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """Transactional unit-of-work boundary.

    Commits when the context exits cleanly, rolls back on any exception,
    and always closes the underlying session.
    """
    session = session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db_session(session_factory: sessionmaker[Session]) -> Generator[Session, None, None]:
    """FastAPI-ready dependency generator wrapping ``session_scope``."""
    with session_scope(session_factory) as session:
        yield session
