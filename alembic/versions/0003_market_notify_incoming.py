"""Market price search, alert delivery tracking, and recurring incoming payments.

Revision ID: 0003_market_notify_incoming
Revises: 0002_timestamps_and_features
Create Date: 2026-12-22
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003_market_notify_incoming"
down_revision: str | None = "0002_timestamps_and_features"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_TABLES = ["market_offers", "incoming_payments", "incoming_cycles"]

UPGRADE = [
    # ---- market search on tracked items (identical / similar products elsewhere)
    "ALTER TABLE tracked_items ADD COLUMN IF NOT EXISTS next_market_at timestamptz NOT NULL DEFAULT now()",
    "ALTER TABLE tracked_items ADD COLUMN IF NOT EXISTS last_market_at timestamptz",
    "ALTER TABLE tracked_items ADD COLUMN IF NOT EXISTS market_query text",
    "ALTER TABLE tracked_items ADD COLUMN IF NOT EXISTS gtin text",
    "ALTER TABLE tracked_items ADD COLUMN IF NOT EXISTS brand text",
    "ALTER TABLE tracked_items ADD COLUMN IF NOT EXISTS model text",
    "ALTER TABLE tracked_items ADD COLUMN IF NOT EXISTS line_no int",
    "CREATE INDEX IF NOT EXISTS ix_tracked_market_due ON tracked_items (active, next_market_at)",
    """
    CREATE TABLE market_offers (
      id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      tracked_item_id  uuid NOT NULL REFERENCES tracked_items (id) ON DELETE CASCADE,
      user_id          text NOT NULL,
      source           text NOT NULL,
      retailer         text NOT NULL,
      title            text NOT NULL,
      url              text NOT NULL,
      price            numeric(12,2) NOT NULL CHECK (price > 0),
      currency         char(3) NOT NULL DEFAULT 'USD',
      in_stock         boolean,
      match            text NOT NULL CHECK (match IN ('identical', 'similar')),
      score            numeric(4,3) NOT NULL,
      reason           text,
      first_seen_at    timestamptz NOT NULL DEFAULT now(),
      last_seen_at     timestamptz NOT NULL DEFAULT now(),
      created_at       timestamptz NOT NULL DEFAULT now(),
      updated_at       timestamptz NOT NULL DEFAULT now(),
      UNIQUE (tracked_item_id, url)
    )
    """,
    "CREATE INDEX ix_market_offers_item_price ON market_offers (tracked_item_id, price)",
    "CREATE INDEX ix_market_offers_user ON market_offers (user_id, last_seen_at DESC)",
    # ---- alert delivery (email / SMS) bookkeeping
    "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS notified_at timestamptz",
    "CREATE INDEX IF NOT EXISTS ix_alerts_unnotified ON alerts (created_at) WHERE notified_at IS NULL",
    # ---- recurring incoming payments (rent, interest, fees, commission, referrals ...)
    """
    CREATE TABLE incoming_payments (
      id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      user_id             text NOT NULL,
      kind                text NOT NULL CHECK (kind IN
                            ('rent', 'interest', 'fee', 'commission', 'referral', 'other')),
      payer               text NOT NULL,
      amount              numeric(12,2) NOT NULL CHECK (amount > 0),
      currency            char(3) NOT NULL DEFAULT 'USD',
      frequency           text NOT NULL DEFAULT 'monthly'
                            CHECK (frequency IN ('monthly', 'quarterly', 'yearly')),
      expected_day        int NOT NULL CHECK (expected_day BETWEEN 1 AND 31),
      start_date          date NOT NULL,
      until_date          date,
      last_received_date  date,
      alert_email         boolean NOT NULL DEFAULT true,
      alert_sms           boolean NOT NULL DEFAULT false,
      notes               text,
      active              boolean NOT NULL DEFAULT true,
      created_at          timestamptz NOT NULL DEFAULT now(),
      updated_at          timestamptz NOT NULL DEFAULT now(),
      CHECK (until_date IS NULL OR until_date >= start_date)
    )
    """,
    "CREATE INDEX ix_incoming_user ON incoming_payments (user_id, active)",
    """
    CREATE TABLE incoming_cycles (
      id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      payment_id       uuid NOT NULL REFERENCES incoming_payments (id) ON DELETE CASCADE,
      user_id          text NOT NULL,
      due_date         date NOT NULL,
      amount           numeric(12,2) NOT NULL,
      status           text NOT NULL DEFAULT 'pending' CHECK (status IN
                         ('pending', 'not_received', 'received', 'overdue', 'skipped')),
      received_on      date,
      received_amount  numeric(12,2),
      confirmed_via    text CHECK (confirmed_via IN ('web', 'email', 'sms', 'api', 'auto')),
      reply_code       char(6) NOT NULL UNIQUE,
      prompts_sent     int NOT NULL DEFAULT 0,
      last_prompt_on   date,
      created_at       timestamptz NOT NULL DEFAULT now(),
      updated_at       timestamptz NOT NULL DEFAULT now(),
      UNIQUE (payment_id, due_date)
    )
    """,
    "CREATE INDEX ix_cycles_user_status ON incoming_cycles (user_id, status, due_date)",
] + [
    f"""CREATE TRIGGER trg_{t}_updated_at BEFORE UPDATE ON {t}
        FOR EACH ROW EXECUTE FUNCTION set_updated_at()"""
    for t in NEW_TABLES
]

DOWNGRADE = [
    "DROP TABLE IF EXISTS incoming_cycles",
    "DROP TABLE IF EXISTS incoming_payments",
    "DROP INDEX IF EXISTS ix_alerts_unnotified",
    "ALTER TABLE alerts DROP COLUMN IF EXISTS notified_at",
    "DROP TABLE IF EXISTS market_offers",
    "DROP INDEX IF EXISTS ix_tracked_market_due",
] + [
    f"ALTER TABLE tracked_items DROP COLUMN IF EXISTS {c}"
    for c in (
        "line_no",
        "model",
        "brand",
        "gtin",
        "market_query",
        "last_market_at",
        "next_market_at",
    )
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
