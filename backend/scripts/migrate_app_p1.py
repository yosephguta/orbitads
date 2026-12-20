"""
Production migration (PostgreSQL / AWS RDS) for the mobile app — phase 1, session 1.

Creates two new tables and adds two columns to `users`:
  1. app_refresh_tokens   (long-lived rotating refresh tokens for the app)
  2. push_devices         (Expo push tokens, one row per device)
  3. users + last_app_version / last_app_platform   (app version tracking)

The DDL is written to match EXACTLY what SQLModel create_all() generates for the
models (app/models/app_refresh_token.py, push_device.py, user.py), so dev
(create_all) and prod (this migration) produce identical tables. Python-side
`default=`/`default_factory=` values with no server_default become NO PostgreSQL
default here too (the app always supplies them); only created_at carries DEFAULT
now(), matching the models. `expires_at` is NOT NULL with no default (the app sets
it). Text columns use VARCHAR(n) to mirror max_length.

Prod does NOT run create_all (dev-only in lifespan), so new tables need an explicit
CREATE. Idempotent — CREATE TABLE/INDEX IF NOT EXISTS + ADD COLUMN IF NOT EXISTS;
running it twice is a clean no-op. All datetimes are naive UTC (TIMESTAMP WITHOUT
TIME ZONE).

Usage (run from ~/orbitads/backend):
    /home/ubuntu/orbitads/venv/bin/python -m scripts.migrate_app_p1 --dry-run
    /home/ubuntu/orbitads/venv/bin/python -m scripts.migrate_app_p1
"""
import argparse
import asyncio
import os

import asyncpg
from dotenv import load_dotenv

load_dotenv()

STATEMENTS = [
    # 1 — app_refresh_tokens
    """
    CREATE TABLE IF NOT EXISTS app_refresh_tokens (
        id             SERIAL PRIMARY KEY,
        user_id        INTEGER NOT NULL REFERENCES users(id),
        token_hash     VARCHAR(64) NOT NULL,
        device_label   VARCHAR(100),
        created_at     TIMESTAMP NOT NULL DEFAULT now(),
        last_used_at   TIMESTAMP,
        expires_at     TIMESTAMP NOT NULL,
        revoked_at     TIMESTAMP,
        replaced_by_id INTEGER REFERENCES app_refresh_tokens(id),
        CONSTRAINT uq_app_refresh_tokens_token_hash UNIQUE (token_hash)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_app_refresh_tokens_user_id "
    "ON app_refresh_tokens (user_id)",

    # 2 — push_devices
    """
    CREATE TABLE IF NOT EXISTS push_devices (
        id              SERIAL PRIMARY KEY,
        user_id         INTEGER NOT NULL REFERENCES users(id),
        expo_push_token VARCHAR(255) NOT NULL,
        platform        VARCHAR(10) NOT NULL,
        app_version     VARCHAR(20),
        created_at      TIMESTAMP NOT NULL DEFAULT now(),
        last_seen_at    TIMESTAMP,
        disabled_at     TIMESTAMP,
        CONSTRAINT uq_push_devices_expo_push_token UNIQUE (expo_push_token)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_push_devices_user_id "
    "ON push_devices (user_id)",

    # 3 — users: app version tracking (mirrors last_extension_version VARCHAR(20))
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_app_version VARCHAR(20)",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_app_platform VARCHAR(20)",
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
        description="Create app_refresh_tokens + push_devices tables and add users "
                    "app-version columns."
    )
    parser.add_argument("--dry-run", action="store_true", help="Print statements without executing.")
    args = parser.parse_args()
    asyncio.run(migrate(args.dry_run))
