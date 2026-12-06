"""
Production migration (PostgreSQL / AWS RDS) for Step 4 — Sales Practice + prep.

Creates four new tables and adds the Practice add-on columns to `dealerships`:
  1. appointment_preps              (created FIRST — practice_sessions.prep_id → it)
  2. practice_sessions
  3. practice_turns                 (transcript; purged after 30 days)
  4. dealership_activity_events     (product-usage tracking)
  5. dealerships + practice_addon_status / _subscription_id / _current_period_end

The DDL is written to match EXACTLY what SQLModel create_all() generates for the
models (verified column-by-column against a scratch schema), so dev (create_all)
and prod (this migration) produce identical tables. Note that Python-side
`default=` values (status, counted, rep_turns, voice_chars) become NO PostgreSQL
server-default in create_all, so they are NOT NULL with no DB default here too —
the app always supplies them. Only cost_usd (DEFAULT 0) and the created/started
timestamps (DEFAULT now()) carry server defaults, matching the models.

Text/JSON columns use bare VARCHAR (no length) because a SQLModel `Optional[str]`
with no max_length maps to AutoString → VARCHAR(no length) in create_all. This is
functionally identical to TEXT in PostgreSQL.

Prod does NOT run create_all (dev-only in lifespan), so new tables need an explicit
CREATE. Idempotent — CREATE TABLE/INDEX IF NOT EXISTS + ADD COLUMN IF NOT EXISTS;
running it twice is a clean no-op. All datetimes are naive UTC (TIMESTAMP WITHOUT
TIME ZONE).

Usage (run from ~/orbitads/backend):
    /home/ubuntu/orbitads/venv/bin/python -m scripts.migrate_step4_practice --dry-run
    /home/ubuntu/orbitads/venv/bin/python -m scripts.migrate_step4_practice
"""
import argparse
import asyncio
import os

import asyncpg
from dotenv import load_dotenv

load_dotenv()

STATEMENTS = [
    # 1 — appointment_preps (first: practice_sessions.prep_id references it)
    """
    CREATE TABLE IF NOT EXISTS appointment_preps (
        id                 SERIAL PRIMARY KEY,
        user_id            INTEGER NOT NULL REFERENCES users(id),
        dealership_id      INTEGER NOT NULL REFERENCES dealerships(id),
        customer_name      VARCHAR(100) NOT NULL,
        inventory_ids_json VARCHAR,
        notes              VARCHAR,
        briefing_json      VARCHAR,
        language           VARCHAR(2) NOT NULL,
        cost_usd           NUMERIC(10, 4) NOT NULL DEFAULT 0,
        created_at         TIMESTAMP NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_appointment_preps_dealership_created "
    "ON appointment_preps (dealership_id, created_at)",

    # 2 — practice_sessions
    """
    CREATE TABLE IF NOT EXISTS practice_sessions (
        id               SERIAL PRIMARY KEY,
        user_id          INTEGER NOT NULL REFERENCES users(id),
        dealership_id    INTEGER NOT NULL REFERENCES dealerships(id),
        inventory_id     INTEGER REFERENCES dealership_inventory(id),
        prep_id          INTEGER REFERENCES appointment_preps(id),
        scenario         VARCHAR(30) NOT NULL,
        difficulty       VARCHAR(10) NOT NULL,
        language         VARCHAR(2) NOT NULL,
        status           VARCHAR(10) NOT NULL,
        counted          BOOLEAN NOT NULL,
        rep_turns        INTEGER NOT NULL,
        started_at       TIMESTAMP NOT NULL DEFAULT now(),
        first_message_at TIMESTAMP,
        ended_at         TIMESTAMP,
        scores_json      VARCHAR,
        summary          VARCHAR,
        tips_json        VARCHAR,
        cost_usd         NUMERIC(10, 4) NOT NULL DEFAULT 0,
        voice_chars      INTEGER NOT NULL,
        created_at       TIMESTAMP NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_practice_sessions_user_started "
    "ON practice_sessions (user_id, started_at)",
    "CREATE INDEX IF NOT EXISTS ix_practice_sessions_dealership_started "
    "ON practice_sessions (dealership_id, started_at)",

    # 3 — practice_turns (transcript; purged after 30 days)
    """
    CREATE TABLE IF NOT EXISTS practice_turns (
        id         SERIAL PRIMARY KEY,
        session_id INTEGER NOT NULL REFERENCES practice_sessions(id),
        idx        INTEGER NOT NULL,
        role       VARCHAR(10) NOT NULL,
        text       VARCHAR,
        input_mode VARCHAR(10),
        created_at TIMESTAMP NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_practice_turns_session_idx "
    "ON practice_turns (session_id, idx)",

    # 4 — dealership_activity_events (product-usage tracking)
    """
    CREATE TABLE IF NOT EXISTS dealership_activity_events (
        id            SERIAL PRIMARY KEY,
        user_id       INTEGER NOT NULL REFERENCES users(id),
        dealership_id INTEGER NOT NULL REFERENCES dealerships(id),
        event_type    VARCHAR(40) NOT NULL,
        inventory_id  INTEGER,
        ref_id        INTEGER,
        meta_json     VARCHAR,
        created_at    TIMESTAMP NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_dealership_activity_dealership_created "
    "ON dealership_activity_events (dealership_id, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_dealership_activity_user_created "
    "ON dealership_activity_events (user_id, created_at)",

    # 5 — dealerships: Practice add-on columns (Option A)
    "ALTER TABLE dealerships ADD COLUMN IF NOT EXISTS practice_addon_status VARCHAR(20)",
    "ALTER TABLE dealerships ADD COLUMN IF NOT EXISTS practice_addon_subscription_id VARCHAR(255)",
    "ALTER TABLE dealerships ADD COLUMN IF NOT EXISTS practice_addon_current_period_end TIMESTAMP",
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
        description="Create step-4 practice/prep/activity tables + dealership add-on columns."
    )
    parser.add_argument("--dry-run", action="store_true", help="Print statements without executing.")
    args = parser.parse_args()
    asyncio.run(migrate(args.dry_run))
