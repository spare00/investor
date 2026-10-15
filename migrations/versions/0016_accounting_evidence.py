"""Persist immutable normalized accounting evidence with coverage declarations."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0016_accounting_evidence"
down_revision = "0015_currency_balances"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "accounting_evidence",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("checksum", sa.String(64), nullable=False),
        sa.Column("source_document_sha256", sa.String(64), nullable=False),
        sa.Column("source", sa.String(128), nullable=False),
        sa.Column("account_reference", sa.String(128), nullable=False),
        sa.Column("broker_environment", sa.String(16), nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "payload",
            sa.JSON().with_variant(postgresql.JSONB(), "postgresql"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("checksum", name="uq_accounting_evidence_checksum"),
    )
    op.create_index(
        "ix_accounting_evidence_account_reference", "accounting_evidence", ["account_reference"]
    )


def downgrade() -> None:
    op.drop_index("ix_accounting_evidence_account_reference", table_name="accounting_evidence")
    op.drop_table("accounting_evidence")
