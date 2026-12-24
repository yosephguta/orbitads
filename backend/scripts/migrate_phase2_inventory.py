"""
Production migration (PostgreSQL / AWS RDS) — phase 2 inventory groundwork (S1).

Adds inventory columns + three new tables, and migrates the legacy 'removed'
status to 'sold'. The DDL is written to match EXACTLY what SQLModel create_all()
generates for the models (app/models/dealership_inventory.py, dealership.py,
inventory_import.py, price_label_rule.py, inventory_csv_mapping.py), so dev
(create_all) and prod (this migration) produce identical tables.

What it does (idempotent — CREATE/ALTER ... IF NOT EXISTS; running twice is a
clean no-op):
  1. CREATE inventory_imports            (before the dealership_inventory FK)
  2. CREATE dealership_price_label_rules
  3. CREATE inventory_csv_mappings
  4. dealership_inventory + msrp, price_lines_json, raw_json, sold_at,
     sold_reason, last_import_id (FK → inventory_imports)
  5. dealerships + inventory_updated_at, window_sticker_url_template,
     window_sticker_condition, pricing_approved
  6. Migrate status 'removed' → 'sold' (sold_reason='manual', sold_at from the
     old removed_at) — one-time data fix; a no-op after the first run.

Python-side default=/default_factory values with no server_default become NO
PostgreSQL default here too (the app always supplies them); columns carrying a
server_default (status/counts/complete/pricing_approved/*_at) get the matching
DEFAULT. All datetimes are naive UTC (TIMESTAMP WITHOUT TIME ZONE, bug #24).

Prod does NOT run create_all (dev-only in lifespan), so new tables need an
explicit CREATE.

Usage (run from ~/orbitads/backend):
    /home/ubuntu/orbitads/venv/bin/python -m scripts.migrate_phase2_inventory --dry-run
    /home/ubuntu/orbitads/venv/bin/python -m scripts.migrate_phase2_inventory
"""
import argparse
import asyncio
import os
from pathlib import Path

import asyncpg
from dotenv import load_dotenv

# Explicit .env load so this works regardless of CWD (never find_dotenv()).
_env_path = Path(__file__).resolve().parent.parent / ".env"
if _env_path.exists():
    load_dotenv(_env_path, override=False)
else:
    load_dotenv()

STATEMENTS = [
    # 1 — inventory_imports (created first: dealership_inventory.last_import_id FKs it)
    """
    CREATE TABLE IF NOT EXISTS inventory_imports (
        id               SERIAL PRIMARY KEY,
        dealership_id    INTEGER NOT NULL REFERENCES dealerships(id),
        source           VARCHAR(20) NOT NULL,
        started_by       INTEGER REFERENCES users(id),
        started_at       TIMESTAMP NOT NULL DEFAULT now(),
        finished_at      TIMESTAMP,
        complete         BOOLEAN NOT NULL DEFAULT false,
        received         INTEGER NOT NULL DEFAULT 0,
        created          INTEGER NOT NULL DEFAULT 0,
        updated          INTEGER NOT NULL DEFAULT 0,
        reactivated      INTEGER NOT NULL DEFAULT 0,
        skipped          INTEGER NOT NULL DEFAULT 0,
        missing          INTEGER NOT NULL DEFAULT 0,
        missing_ids_json TEXT,
        status           VARCHAR(25) NOT NULL DEFAULT 'in_progress',
        confirmed_by     INTEGER REFERENCES users(id),
        confirmed_at     TIMESTAMP
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_inventory_imports_dealership_started "
    "ON inventory_imports (dealership_id, started_at)",

    # 2 — dealership_price_label_rules
    """
    CREATE TABLE IF NOT EXISTS dealership_price_label_rules (
        id               SERIAL PRIMARY KEY,
        dealership_id    INTEGER NOT NULL REFERENCES dealerships(id),
        condition        VARCHAR(10) NOT NULL,
        normalized_label VARCHAR(120) NOT NULL,
        display_label    VARCHAR(120),
        kind             VARCHAR(12) NOT NULL DEFAULT 'unknown',
        is_advertised    BOOLEAN NOT NULL DEFAULT false,
        approved_by      INTEGER REFERENCES users(id),
        approved_at      TIMESTAMP,
        created_at       TIMESTAMP NOT NULL DEFAULT now(),
        updated_at       TIMESTAMP NOT NULL DEFAULT now(),
        CONSTRAINT uq_price_label_rule_dealership_condition_label
            UNIQUE (dealership_id, condition, normalized_label)
    )
    """,

    # 3 — inventory_csv_mappings
    """
    CREATE TABLE IF NOT EXISTS inventory_csv_mappings (
        id            SERIAL PRIMARY KEY,
        dealership_id INTEGER NOT NULL REFERENCES dealerships(id),
        mapping_json  TEXT,
        updated_by    INTEGER REFERENCES users(id),
        updated_at    TIMESTAMP NOT NULL DEFAULT now(),
        CONSTRAINT uq_inventory_csv_mappings_dealership UNIQUE (dealership_id)
    )
    """,

    # 4 — dealership_inventory new columns
    "ALTER TABLE dealership_inventory ADD COLUMN IF NOT EXISTS msrp INTEGER",
    "ALTER TABLE dealership_inventory ADD COLUMN IF NOT EXISTS price_lines_json TEXT",
    "ALTER TABLE dealership_inventory ADD COLUMN IF NOT EXISTS raw_json TEXT",
    "ALTER TABLE dealership_inventory ADD COLUMN IF NOT EXISTS sold_at TIMESTAMP",
    "ALTER TABLE dealership_inventory ADD COLUMN IF NOT EXISTS sold_reason VARCHAR(30)",
    "ALTER TABLE dealership_inventory ADD COLUMN IF NOT EXISTS last_import_id "
    "INTEGER REFERENCES inventory_imports(id)",

    # 5 — dealerships new columns
    "ALTER TABLE dealerships ADD COLUMN IF NOT EXISTS inventory_updated_at TIMESTAMP",
    "ALTER TABLE dealerships ADD COLUMN IF NOT EXISTS window_sticker_url_template VARCHAR(500)",
    "ALTER TABLE dealerships ADD COLUMN IF NOT EXISTS window_sticker_condition VARCHAR(10)",
    "ALTER TABLE dealerships ADD COLUMN IF NOT EXISTS pricing_approved "
    "BOOLEAN NOT NULL DEFAULT false",

    # 6 — migrate legacy 'removed' → 'sold' (one-time; no-op after first run)
    "UPDATE dealership_inventory "
    "SET status = 'sold', "
    "    sold_reason = COALESCE(sold_reason, 'manual'), "
    "    sold_at = COALESCE(sold_at, removed_at, updated_at) "
    "WHERE status = 'removed'",
]


async def migrate(dry_run: bool):
    if dry_run:
        print("DRY RUN — the following statements would be executed:\n")
        for stmt in STATEMENTS:
            print(" ".join(stmt.split()))
            print()
        print("DRY RUN — nothing executed.")
        return

    conn = await asyncpg.connect(os.getenv("DATABASE_URL").replace("+asyncpg", ""))
    try:
        for stmt in STATEMENTS:
            result = await conn.execute(stmt)
            print("OK:", " ".join(stmt.split())[:70], f"-> {result}")
    finally:
        await conn.close()
    print("Migration complete.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Phase 2 inventory schema: new columns + import/label/csv tables, "
                    "migrate removed→sold."
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="Print statements without executing.")
    args = parser.parse_args()
    asyncio.run(migrate(args.dry_run))
