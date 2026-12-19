"""Timestamps on every table (created_at / updated_at + trigger) and feature columns.

Revision ID: 0002_timestamps_and_features
Revises: 0001_baseline
Create Date: 2026-12-18
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002_timestamps_and_features"
down_revision: str | None = "0001_baseline"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = [
    "spend_ledger",
    "card_statements",
    "card_transactions",
    "events",
    "event_items",
    "tracked_items",
    "policies",
    "alerts",
]

UPGRADE = [
    """
    CREATE OR REPLACE FUNCTION set_updated_at() RETURNS trigger AS $$
    BEGIN
      NEW.updated_at = now();
      RETURN NEW;
    END;
    $$ LANGUAGE plpgsql
    """,
    # created_at / updated_at everywhere (spend_ledger already has both)
    "ALTER TABLE card_statements ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT now()",
    "ALTER TABLE card_statements ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now()",
    "ALTER TABLE card_transactions ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT now()",
    "ALTER TABLE card_transactions ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now()",
    "ALTER TABLE events ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now()",
    "ALTER TABLE event_items ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT now()",
    "ALTER TABLE event_items ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now()",
    "ALTER TABLE tracked_items ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now()",
    "ALTER TABLE policies ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now()",
    "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now()",
    "ALTER TABLE price_observations ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT now()",
    # Feature columns
    "ALTER TABLE card_statements ADD COLUMN IF NOT EXISTS nickname text",
    "ALTER TABLE card_statements ADD COLUMN IF NOT EXISTS filename text",
    "ALTER TABLE card_statements ADD COLUMN IF NOT EXISTS status text NOT NULL DEFAULT 'queued'",
    "ALTER TABLE card_statements ADD COLUMN IF NOT EXISTS error text",
    "ALTER TABLE card_statements ADD COLUMN IF NOT EXISTS txn_count int NOT NULL DEFAULT 0",
    "CREATE INDEX IF NOT EXISTS ix_card_statements_user ON card_statements (user_id, imported_at DESC)",
    "ALTER TABLE events ADD COLUMN IF NOT EXISTS budget numeric(12,2)",
    "ALTER TABLE event_items ADD COLUMN IF NOT EXISTS store text",
    "ALTER TABLE tracked_items ADD COLUMN IF NOT EXISTS stores text",
    "ALTER TABLE tracked_items ADD COLUMN IF NOT EXISTS notes text",
    "ALTER TABLE tracked_items ADD COLUMN IF NOT EXISTS last_checked_at timestamptz",
    "ALTER TABLE tracked_items ADD COLUMN IF NOT EXISTS last_error text",
    "CREATE INDEX IF NOT EXISTS ix_tracked_purchase ON tracked_items (purchase_id)",
    "ALTER TABLE policies ADD COLUMN IF NOT EXISTS policy_ref text",
    "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS link text",
    "CREATE INDEX IF NOT EXISTS ix_spend_source_ref ON spend_ledger (source, source_ref)",
] + [
    f"""CREATE TRIGGER trg_{t}_updated_at BEFORE UPDATE ON {t}
        FOR EACH ROW EXECUTE FUNCTION set_updated_at()"""
    for t in TABLES
]

DOWNGRADE = [f"DROP TRIGGER IF EXISTS trg_{t}_updated_at ON {t}" for t in TABLES] + [
    "DROP INDEX IF EXISTS ix_spend_source_ref",
    "ALTER TABLE alerts DROP COLUMN IF EXISTS link",
    "ALTER TABLE policies DROP COLUMN IF EXISTS policy_ref",
    "DROP INDEX IF EXISTS ix_tracked_purchase",
    "ALTER TABLE tracked_items DROP COLUMN IF EXISTS last_error",
    "ALTER TABLE tracked_items DROP COLUMN IF EXISTS last_checked_at",
    "ALTER TABLE tracked_items DROP COLUMN IF EXISTS notes",
    "ALTER TABLE tracked_items DROP COLUMN IF EXISTS stores",
    "ALTER TABLE event_items DROP COLUMN IF EXISTS store",
    "ALTER TABLE events DROP COLUMN IF EXISTS budget",
    "DROP INDEX IF EXISTS ix_card_statements_user",
    "ALTER TABLE card_statements DROP COLUMN IF EXISTS txn_count",
    "ALTER TABLE card_statements DROP COLUMN IF EXISTS error",
    "ALTER TABLE card_statements DROP COLUMN IF EXISTS status",
    "ALTER TABLE card_statements DROP COLUMN IF EXISTS filename",
    "ALTER TABLE card_statements DROP COLUMN IF EXISTS nickname",
    "ALTER TABLE price_observations DROP COLUMN IF EXISTS created_at",
    "ALTER TABLE alerts DROP COLUMN IF EXISTS updated_at",
    "ALTER TABLE policies DROP COLUMN IF EXISTS updated_at",
    "ALTER TABLE tracked_items DROP COLUMN IF EXISTS updated_at",
    "ALTER TABLE event_items DROP COLUMN IF EXISTS updated_at",
    "ALTER TABLE event_items DROP COLUMN IF EXISTS created_at",
    "ALTER TABLE events DROP COLUMN IF EXISTS updated_at",
    "ALTER TABLE card_transactions DROP COLUMN IF EXISTS updated_at",
    "ALTER TABLE card_transactions DROP COLUMN IF EXISTS created_at",
    "ALTER TABLE card_statements DROP COLUMN IF EXISTS updated_at",
    "ALTER TABLE card_statements DROP COLUMN IF EXISTS created_at",
    "DROP FUNCTION IF EXISTS set_updated_at()",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
