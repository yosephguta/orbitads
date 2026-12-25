"""
Production migration (PostgreSQL / AWS RDS) — phase 2 S4: jobs.inventory_id.

Adds one nullable column so a generated video can be linked to the
dealership-inventory car it was made from (make-a-video-from-inventory, and the
auto-link by VIN for existing extension jobs). The DDL matches EXACTLY what
SQLModel create_all() generates for app/models/job.py:

    inventory_id: Optional[int] = Field(default=None,
        foreign_key="dealership_inventory.id")

→ INTEGER column with a FK to dealership_inventory(id); no default (old jobs NULL).

Idempotent (ADD COLUMN IF NOT EXISTS; running twice is a clean no-op). Runs at
the S4 release, AFTER migrate_phase2_inventory (dealership_inventory must already
exist for the FK), BEFORE the restart that loads the new code.

Usage (run from ~/orbitads/backend):
    /home/ubuntu/orbitads/venv/bin/python -m scripts.migrate_s4_jobs_inventory --dry-run
    /home/ubuntu/orbitads/venv/bin/python -m scripts.migrate_s4_jobs_inventory
"""
import argparse
import asyncio
import os
from pathlib import Path

import asyncpg
from dotenv import load_dotenv

_env_path = Path(__file__).resolve().parent.parent / ".env"
if _env_path.exists():
    load_dotenv(_env_path, override=False)
else:
    load_dotenv()

STATEMENTS = [
    "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS inventory_id "
    "INTEGER REFERENCES dealership_inventory(id)",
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
        description="Phase 2 S4: add jobs.inventory_id (video→inventory link)."
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="Print statements without executing.")
    args = parser.parse_args()
    asyncio.run(migrate(args.dry_run))
