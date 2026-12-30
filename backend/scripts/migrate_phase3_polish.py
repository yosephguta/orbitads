"""
Production migration (PostgreSQL / AWS RDS): create the `pending_opened_pushes`
table (phase-3 polish, item 3 — "one alert per customer view", 2026-12-29).

Holds a customer "opened" push for ~90s so a "watched" that follows (the autoplay
page normally fires one in ~3s) can supersede it — the rep gets exactly one alert.
A 1-minute cron (app/services/share_push_cron.py) sends the still-unwatched ones.

DDL built to match SQLModel create_all() for the PendingOpenedPush model in
app/models/video_share.py (verified in a scratch schema), so dev (create_all) and
prod (this migration) produce an identical table. Prod does NOT run create_all, so
the new table needs an explicit CREATE. Idempotent (IF NOT EXISTS). Naive UTC.

Usage (run from ~/orbitads/backend):
    /home/ubuntu/orbitads/venv/bin/python -m scripts.migrate_phase3_polish --dry-run
    /home/ubuntu/orbitads/venv/bin/python -m scripts.migrate_phase3_polish
"""
import argparse
import asyncio
import os

import asyncpg
from dotenv import load_dotenv

load_dotenv()

STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS pending_opened_pushes (
        id          SERIAL PRIMARY KEY,
        share_id    INTEGER NOT NULL REFERENCES video_shares(id),
        event_id    INTEGER NOT NULL REFERENCES video_share_events(id),
        user_id     INTEGER NOT NULL REFERENCES users(id),
        viewer_id   VARCHAR(40) NOT NULL,
        due_at      TIMESTAMP NOT NULL,
        created_at  TIMESTAMP NOT NULL DEFAULT now(),
        resolved_at TIMESTAMP,
        resolution  VARCHAR(10),
        CONSTRAINT uq_pending_opened_pushes_event UNIQUE (event_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_pending_opened_pushes_due "
    "ON pending_opened_pushes (due_at, resolved_at)",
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
    parser = argparse.ArgumentParser(description="Create pending_opened_pushes table.")
    parser.add_argument("--dry-run", action="store_true", help="Print statements without executing.")
    args = parser.parse_args()
    asyncio.run(migrate(args.dry_run))
