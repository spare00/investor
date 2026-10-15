"""Preserve raw per-currency broker cash balances for performance reconciliation."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0015_account_currency_balance_snapshots"
down_revision = "0014_method_trials"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "account_currency_balance_snapshots",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("account_id_reference", sa.String(128), nullable=False),
        sa.Column("currency", sa.String(8), nullable=False),
        sa.Column("source_tag", sa.String(64), nullable=False),
        sa.Column("raw_value", sa.String(128), nullable=False),
        sa.Column("balance", sa.Float(), nullable=False),
        sa.Column("is_aggregate_fallback", sa.Boolean(), nullable=False),
        sa.Column("broker_as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column("collected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source_snapshot_id", sa.Uuid(), nullable=True),
        sa.Column("broker_source", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index(
        "ix_account_currency_balance_collected",
        "account_currency_balance_snapshots",
        ["account_id_reference", "collected_at"],
    )
    op.create_index(
        "ix_account_currency_balance_currency",
        "account_currency_balance_snapshots",
        ["currency", "collected_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_account_currency_balance_currency", table_name="account_currency_balance_snapshots")
    op.drop_index("ix_account_currency_balance_collected", table_name="account_currency_balance_snapshots")
    op.drop_table("account_currency_balance_snapshots")
