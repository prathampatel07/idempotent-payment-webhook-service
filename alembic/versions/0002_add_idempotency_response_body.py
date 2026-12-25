"""Add response_body column to idempotency_ledger for deterministic duplicate replay.

Revision ID: 0002_add_idempotency_response_body
Revises: 0001_initial_webhook_schema
Create Date: 2026-12-25 12:15:00+05:30
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0002_add_idempotency_response_body"
down_revision: str | Sequence[str] | None = "0001_initial_webhook_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "idempotency_ledger",
        sa.Column("response_body", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("idempotency_ledger", "response_body")
