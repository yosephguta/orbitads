"""
Production migration (PostgreSQL / AWS RDS): create the `video_shares` and
`video_share_events` tables (step 3, "Send video").

These DDL statements are built to match exactly what SQLModel create_all()
generates for app/models/video_share.py (verified in a scratch schema), so dev
(create_all) and prod (this migration) produce identical tables.

Prod does NOT run create_all (dev-only in lifespan), so new tables need an explicit
CREATE. Idempotent — CREATE TABLE / INDEX IF NOT EXISTS; running it twice is a no-op.
All datetimes are naive UTC (TIMESTAMP WITHOUT TIME ZONE).

Usage (run from ~/orbitads/backend):
    /home/ubuntu/orbitads/venv/bin/python -m scripts.migrate_step3_video_shares --dry-run
    /home/ubuntu/orbitads/venv/bin/python -m scripts.migrate_step3_video_shares
"""
import argparse
import asyncio
import os

import asyncpg
from dotenv import load_dotenv

load_dotenv()

STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS video_shares (
        id            SERIAL PRIMARY KEY,
        token         VARCHAR(32) NOT NULL,
        job_id        INTEGER NOT NULL REFERENCES jobs(id),
        user_id       INTEGER NOT NULL REFERENCES users(id),
        customer_name VARCHAR(100) NOT NULL,
        created_at    TIMESTAMP NOT NULL DEFAULT now(),
        expires_at    TIMESTAMP NOT NULL,
        revoked_at    TIMESTAMP,
        last_event_at TIMESTAMP,
        CONSTRAINT uq_video_shares_token UNIQUE (token)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_video_shares_user_created "
    "ON video_shares (user_id, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_video_shares_job_id "
    "ON video_shares (job_id)",
    """
    CREATE TABLE IF NOT EXISTS video_share_events (
        id         SERIAL PRIMARY KEY,
        share_id   INTEGER NOT NULL REFERENCES video_shares(id),
        event_type VARCHAR(10) NOT NULL,
        viewer_id  VARCHAR(40) NOT NULL,
        created_at TIMESTAMP NOT NULL DEFAULT now(),
        user_agent VARCHAR(200),
        ip_hash    VARCHAR(64)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_video_share_events_share_created "
    "ON video_share_events (share_id, created_at)",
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
    parser = argparse.ArgumentParser(description="Create video_shares + video_share_events tables.")
    parser.add_argument("--dry-run", action="store_true", help="Print statements without executing.")
    args = parser.parse_args()
    asyncio.run(migrate(args.dry_run))
