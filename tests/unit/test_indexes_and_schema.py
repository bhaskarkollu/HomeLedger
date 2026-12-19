import importlib.util
from pathlib import Path

from app.db.indexes import INDEXES

ROOT = Path(__file__).resolve().parents[2]


def test_mongo_index_plan_covers_core_collections() -> None:
    assert {"users", "purchasehistory", "receipts", "deals", "auth_tokens", "invites"} <= set(
        INDEXES
    )
    users = {m.document["name"]: m.document for m in INDEXES["users"]}
    assert users["uniq_email"]["unique"] is True
    deals = {m.document["name"]: m.document for m in INDEXES["deals"]}
    assert deals["ttl_expires"]["expireAfterSeconds"] == 0


def test_baseline_migration_creates_and_drops_every_table() -> None:
    path = ROOT / "alembic" / "versions" / "0001_baseline.py"
    spec = importlib.util.spec_from_file_location("baseline", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    created = {
        s.split("CREATE TABLE")[1].split()[0]
        for s in mod.UPGRADE
        if "CREATE TABLE" in s and "PARTITION OF" not in s
    }
    dropped = {s.split()[-1] for s in mod.DOWNGRADE}
    assert created == dropped
    assert {"spend_ledger", "tracked_items", "price_observations", "alerts", "policies"} <= created
