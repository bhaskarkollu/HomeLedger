"""Baseline schema: spend ledger, card statements, tracked items, price history,
events, policies, alerts.

Revision ID: 0001_baseline
Revises:
Create Date: 2026-12-18
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0001_baseline"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = [
    """
    CREATE TABLE spend_ledger (
      id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      user_id     text NOT NULL,
      member_id   text,
      source      text NOT NULL CHECK (source IN ('purchase', 'statement')),
      source_ref  text NOT NULL,
      line_no     int  NOT NULL DEFAULT 0,
      txn_date    date NOT NULL,
      merchant    text NOT NULL,
      category    text NOT NULL,
      amount      numeric(12,2) NOT NULL,
      card_last4  char(4),
      created_at  timestamptz NOT NULL DEFAULT now(),
      updated_at  timestamptz NOT NULL DEFAULT now(),
      UNIQUE (source, source_ref, line_no)
    )
    """,
    "CREATE INDEX ix_spend_user_member_date ON spend_ledger (user_id, member_id, txn_date)",
    "CREATE INDEX ix_spend_txn_date_brin ON spend_ledger USING brin (txn_date)",
    """
    CREATE TABLE card_statements (
      id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      user_id       text NOT NULL,
      issuer        text,
      card_last4    char(4),
      period_start  date,
      period_end    date,
      file_id       text,
      imported_at   timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE card_transactions (
      id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      statement_id         uuid REFERENCES card_statements (id) ON DELETE CASCADE,
      user_id              text NOT NULL,
      card_last4           char(4),
      txn_date             date NOT NULL,
      merchant             text NOT NULL,
      amount               numeric(12,2) NOT NULL,
      category             text,
      matched_purchase_id  text,
      dedupe_hash          text NOT NULL,
      UNIQUE (user_id, dedupe_hash)
    )
    """,
    "CREATE INDEX ix_card_txn_card_date ON card_transactions (user_id, card_last4, txn_date)",
    """
    CREATE TABLE events (
      id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      user_id     text NOT NULL,
      title       text NOT NULL,
      kind        text NOT NULL,
      event_date  date NOT NULL,
      member_ids  text[] NOT NULL DEFAULT '{}',
      notes       text,
      created_at  timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX ix_events_user_date ON events (user_id, event_date)",
    """
    CREATE TABLE tracked_items (
      id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      user_id               text NOT NULL,
      member_id             text,
      kind                  text NOT NULL CHECK (kind IN ('return', 'watch', 'event')),
      title                 text NOT NULL,
      url                   text,
      retailer_domain       text,
      needs_js              boolean NOT NULL DEFAULT false,
      api_source            text,
      sku                   text,
      baseline_price        numeric(12,2),
      target_price          numeric(12,2),
      purchase_id           text,
      event_id              uuid REFERENCES events (id) ON DELETE CASCADE,
      return_by             date,
      active                boolean NOT NULL DEFAULT true,
      next_check_at         timestamptz NOT NULL DEFAULT now(),
      consecutive_failures  int NOT NULL DEFAULT 0,
      created_at            timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX ix_tracked_due ON tracked_items (active, next_check_at)",
    "CREATE INDEX ix_tracked_user_kind ON tracked_items (user_id, kind)",
    """
    CREATE TABLE price_observations (
      tracked_item_id  uuid NOT NULL REFERENCES tracked_items (id) ON DELETE CASCADE,
      observed_at      timestamptz NOT NULL,
      price            numeric(12,2),
      in_stock         boolean,
      source           text,
      PRIMARY KEY (tracked_item_id, observed_at)
    ) PARTITION BY RANGE (observed_at)
    """,
    # Catch-all partition; monthly partitions are added by a beat task in Phase 5.
    "CREATE TABLE price_observations_default PARTITION OF price_observations DEFAULT",
    """
    CREATE TABLE event_items (
      id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      event_id         uuid NOT NULL REFERENCES events (id) ON DELETE CASCADE,
      title            text NOT NULL,
      budget           numeric(12,2),
      tracked_item_id  uuid REFERENCES tracked_items (id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE policies (
      id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      user_id      text NOT NULL,
      kind         text NOT NULL CHECK (kind IN
                     ('personal', 'home', 'auto', 'rental', 'travel', 'subscription')),
      provider     text NOT NULL,
      name         text,
      premium      numeric(12,2),
      cycle        text,
      start_date   date,
      expiry_date  date NOT NULL,
      auto_renew   boolean NOT NULL DEFAULT false,
      member_ids   text[] NOT NULL DEFAULT '{}',
      created_at   timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX ix_policies_user_expiry ON policies (user_id, expiry_date)",
    """
    CREATE TABLE alerts (
      id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      user_id     text NOT NULL,
      kind        text NOT NULL,
      ref_id      text NOT NULL,
      title       text NOT NULL,
      body        text,
      due_at      timestamptz,
      status      text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'dismissed', 'done')),
      created_at  timestamptz NOT NULL DEFAULT now(),
      UNIQUE NULLS NOT DISTINCT (user_id, kind, ref_id, due_at)
    )
    """,
    "CREATE INDEX ix_alerts_user_status_due ON alerts (user_id, status, due_at)",
]

DOWNGRADE = [
    "DROP TABLE IF EXISTS alerts",
    "DROP TABLE IF EXISTS policies",
    "DROP TABLE IF EXISTS event_items",
    "DROP TABLE IF EXISTS price_observations",
    "DROP TABLE IF EXISTS tracked_items",
    "DROP TABLE IF EXISTS events",
    "DROP TABLE IF EXISTS card_transactions",
    "DROP TABLE IF EXISTS card_statements",
    "DROP TABLE IF EXISTS spend_ledger",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
