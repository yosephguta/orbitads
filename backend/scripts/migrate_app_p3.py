"""
Production migration (PostgreSQL / AWS RDS) for the mobile app — phase 3, session 1.

Adds:
  1. users.default_video_theme   VARCHAR(50)  NULL   — the rep's default app video theme
  2. users.app_price_display     VARCHAR(20)  NOT NULL DEFAULT 'full' — app price display mode
  3. jobs.ready_push_sent_at     TIMESTAMP    NULL   — once-guard for the video-ready/failed push
  4. push_receipts               (pending Expo receipts for the 15-min recheck cron)

The DDL is written to match EXACTLY what SQLModel create_all() generates for the
models (app/models/user.py, job.py, push_receipt.py), so dev (create_all) and prod
(this migration) produce identical tables — verified via scripts/check_schema.py.
`app_price_display` carries DEFAULT 'full' (server_default in the model) and is NOT
NULL, so existing rows backfill cleanly. `default_video_theme` and
`jobs.ready_push_sent_at` are nullable with no default (the app/pipeline set them).
All datetimes are naive UTC (TIMESTAMP WITHOUT TIME ZONE).

Prod does NOT run create_all (dev-only in lifespan), so the new table needs an
explicit CREATE. Idempotent — CREATE TABLE/INDEX IF NOT EXISTS + ADD COLUMN IF NOT
EXISTS; running it twice is a clean no-op.

Usage (run from ~/orbitads/backend):
    /home/ubuntu/orbitads/venv/bin/python -m scripts.migrate_app_p3 --dry-run
    /home/ubuntu/orbitads/venv/bin/python -m scripts.migrate_app_p3
"""
import argparse
import asyncio
import os

import asyncpg
from dotenv import load_dotenv

load_dotenv()

STATEMENTS = [
    # 1 — users: app video theme default (nullable)
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS default_video_theme VARCHAR(50)",

    # 2 — users: app price display mode (NOT NULL, default 'full' backfills existing rows)
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS app_price_display "
    "VARCHAR(20) NOT NULL DEFAULT 'full'",

    # 3 — jobs: once-guard for the mobile video-ready / video-failed push (nullable)
    "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS ready_push_sent_at TIMESTAMP",

    # 4 — push_receipts (pending Expo receipts for the recheck cron)
    """
    CREATE TABLE IF NOT EXISTS push_receipts (
        id              SERIAL PRIMARY KEY,
        ticket_id       VARCHAR(255) NOT NULL,
        expo_push_token VARCHAR(255) NOT NULL,
        created_at      TIMESTAMP NOT NULL DEFAULT now(),
        checked_at      TIMESTAMP,
        CONSTRAINT uq_push_receipts_ticket_id UNIQUE (ticket_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_push_receipts_checked_at "
    "ON push_receipts (checked_at)",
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
            await conn.execute(stmt)
            print("OK:", " ".join(stmt.split())[:70])
    finally:
        await conn.close()
    print("Migration complete.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Add app phase-3 user columns, jobs.ready_push_sent_at, and the "
                    "push_receipts table."
    )
    parser.add_argument("--dry-run", action="store_true", help="Print statements without executing.")
    args = parser.parse_args()
    asyncio.run(migrate(args.dry_run))
