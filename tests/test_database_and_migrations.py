"""Tests for database connectivity, session boundaries, UTC timestamps, and migrations."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.db.base import Base
from app.db.models import PaymentRecord, WebhookEvent
from app.db.session import create_db_engine, create_session_factory, session_scope
from tests.conftest import build_alembic_config


def test_database_connection_and_sqlite_foreign_keys_enabled(migrated_engine: Engine) -> None:
    with migrated_engine.connect() as conn:
        assert conn.execute(text("SELECT 1")).scalar_one() == 1
        assert conn.execute(text("PRAGMA foreign_keys")).scalar_one() == 1


def test_session_scope_commits_and_rolls_back(session_factory: sessionmaker[Session]) -> None:
    with session_scope(session_factory) as session:
        session.add(
            PaymentRecord(
                provider="razorpay",
                provider_payment_id="pay_commit_001",
                amount_minor=150000,
                currency="INR",
            )
        )

    with session_scope(session_factory) as session:
        saved = (
            session.query(PaymentRecord)
            .filter_by(provider="razorpay", provider_payment_id="pay_commit_001")
            .one()
        )
        assert saved.amount_minor == 150000
        assert saved.currency == "INR"

    with pytest.raises(RuntimeError, match="boom"):
        with session_scope(session_factory) as session:
            session.add(
                PaymentRecord(
                    provider="razorpay",
                    provider_payment_id="pay_rollback_001",
                    amount_minor=250000,
                    currency="INR",
                )
            )
            raise RuntimeError("boom")

    with session_scope(session_factory) as session:
        missing = (
            session.query(PaymentRecord)
            .filter_by(provider="razorpay", provider_payment_id="pay_rollback_001")
            .one_or_none()
        )
        assert missing is None


def test_utc_datetime_normalizes_ist_and_rejects_naive(
    session_factory: sessionmaker[Session],
) -> None:
    ist = timezone(timedelta(hours=5, minutes=30))
    ist_event_time = datetime(2026, 12, 23, 0, 30, 0, tzinfo=ist)

    with session_scope(session_factory) as session:
        event = WebhookEvent(
            provider="razorpay",
            provider_event_id="evt_tz_001",
            event_type="payment.captured",
            payload_hash="a" * 64,
            raw_payload='{"event":"payment.captured"}',
            provider_event_at=ist_event_time,
        )
        session.add(event)

    with session_scope(session_factory) as session:
        stored = session.query(WebhookEvent).filter_by(provider_event_id="evt_tz_001").one()
        assert stored.provider_event_at.tzinfo == timezone.utc
        assert stored.provider_event_at == datetime(2026, 12, 22, 19, 0, 0, tzinfo=timezone.utc)

    with pytest.raises(Exception, match="Naive datetimes"):
        with session_scope(session_factory) as session:
            session.add(
                WebhookEvent(
                    provider="razorpay",
                    provider_event_id="evt_tz_naive",
                    event_type="payment.captured",
                    payload_hash="b" * 64,
                    raw_payload='{"event":"payment.captured"}',
                    provider_event_at=datetime(2026, 12, 23, 10, 0, 0),
                )
            )


def test_migrations_upgrade_downgrade_reupgrade_and_match_models(tmp_path: Path) -> None:
    db_url = f"sqlite:///{(tmp_path / 'migration_cycle.db').as_posix()}"
    cfg = build_alembic_config(db_url)
    expected_tables = {"payment_records", "webhook_events", "idempotency_ledger"}

    # Clean upgrade
    command.upgrade(cfg, "head")
    engine = create_db_engine(Settings(_env_file=None, APP_ENV="testing", DATABASE_URL=db_url))
    try:
        inspector = inspect(engine)
        migrated_tables = set(inspector.get_table_names()) - {"alembic_version"}
        assert migrated_tables == expected_tables

        # Verify column names, unique constraints, foreign keys, and indexes match ORM metadata.
        for table_name in expected_tables:
            model_table = Base.metadata.tables[table_name]
            db_columns = {col["name"] for col in inspector.get_columns(table_name)}
            model_columns = {col.name for col in model_table.columns}
            assert db_columns == model_columns, f"Column drift on {table_name}"

            db_uniques = {
                tuple(uq["column_names"]) for uq in inspector.get_unique_constraints(table_name)
            }
            model_uniques = {
                tuple(col.name for col in c.columns)
                for c in model_table.constraints
                if c.__class__.__name__ == "UniqueConstraint"
            }
            assert db_uniques == model_uniques, f"Unique constraint drift on {table_name}"

            db_indexes = {idx["name"] for idx in inspector.get_indexes(table_name)}
            model_indexes = {idx.name for idx in model_table.indexes}
            assert model_indexes.issubset(db_indexes), f"Missing index on {table_name}"

            db_fks = {
                (tuple(fk["constrained_columns"]), fk["referred_table"])
                for fk in inspector.get_foreign_keys(table_name)
            }
            model_fks = {
                (
                    tuple(fk.parent.name for fk in fk_constraint.elements),
                    next(iter(fk_constraint.elements)).column.table.name,
                )
                for fk_constraint in model_table.foreign_key_constraints
            }
            assert db_fks == model_fks, f"FK drift on {table_name}"
    finally:
        engine.dispose()

    # Reversible downgrade to base
    command.downgrade(cfg, "base")
    engine = create_db_engine(Settings(_env_file=None, APP_ENV="testing", DATABASE_URL=db_url))
    try:
        remaining = set(inspect(engine).get_table_names()) - {"alembic_version"}
        assert remaining == set()
    finally:
        engine.dispose()

    # Re-apply upgrade cleanly
    command.upgrade(cfg, "head")
    engine = create_db_engine(Settings(_env_file=None, APP_ENV="testing", DATABASE_URL=db_url))
    try:
        reapplied = set(inspect(engine).get_table_names()) - {"alembic_version"}
        assert reapplied == expected_tables
    finally:
        engine.dispose()


def test_offline_postgresql_sql_generation(capsys: pytest.CaptureFixture[str]) -> None:
    cfg = build_alembic_config("postgresql+psycopg://user:pass@localhost:5432/webhooks")

    command.upgrade(cfg, "head", sql=True)
    ddl = capsys.readouterr().out
    assert "CREATE TABLE payment_records" in ddl
    assert "CREATE TABLE webhook_events" in ddl
    assert "CREATE TABLE idempotency_ledger" in ddl
    assert "ADD COLUMN response_body TEXT" in ddl
    assert "TIMESTAMP WITH TIME ZONE" in ddl
    assert "uq_webhook_events_provider_event_id" in ddl
    assert "uq_idempotency_ledger_key" in ddl
    assert "ck_payment_records_amount_minor_non_negative" in ddl
    assert "ck_webhook_events_ck_" not in ddl
    assert "ck_payment_records_ck_" not in ddl
    assert "ck_idempotency_ledger_ck_" not in ddl
