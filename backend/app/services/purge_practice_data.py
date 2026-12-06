from __future__ import annotations

"""
Purge practice/prep retention data (step 4) — run daily as a cron.

Retention (DECISIONS.md "Sales practice + appointment prep"):
  - practice_turns (transcripts) → deleted after 30 days. The practice_sessions
    row (scores + manager-safe summary) is kept forever.
  - appointment_preps.notes + briefing_json → nulled after 90 days (they hold
    customer PII). The row + its counts stay.

Idempotent: re-running deletes/nulls nothing already purged. Opens its own session,
naive UTC (bug #24). Prints a summary (the cron redirects to a log — unlike the
failure-alert cron, which has no redirect; don't repeat that gap).
"""

import asyncio
from datetime import datetime, timedelta

from sqlalchemy import delete, update

from app.models.appointment_prep import AppointmentPrep
from app.models.practice import PracticeSession, PracticeTurn

TURN_RETENTION_DAYS = 30
PREP_RETENTION_DAYS = 90


async def purge() -> dict:
    from app.core.database import AsyncSessionLocal

    now = datetime.utcnow()
    turn_cutoff = now - timedelta(days=TURN_RETENTION_DAYS)
    prep_cutoff = now - timedelta(days=PREP_RETENTION_DAYS)

    result = {"turns_deleted": 0, "preps_nulled": 0}

    async with AsyncSessionLocal() as session:
        # Delete transcript rows for sessions whose turns are older than 30 days.
        # Keyed on the turn's own created_at (each turn stamps its time).
        del_res = await session.exec(
            delete(PracticeTurn).where(PracticeTurn.created_at < turn_cutoff)
        )
        result["turns_deleted"] = del_res.rowcount or 0

        # Null prep notes + briefing for preps older than 90 days that still have data.
        upd_res = await session.exec(
            update(AppointmentPrep)
            .where(
                AppointmentPrep.created_at < prep_cutoff,
                (AppointmentPrep.notes.is_not(None))
                | (AppointmentPrep.briefing_json.is_not(None)),
            )
            .values(notes=None, briefing_json=None)
        )
        result["preps_nulled"] = upd_res.rowcount or 0

        await session.commit()

    print(f"[purge] practice data: {result} (as of {now.isoformat()}Z)")
    return result


if __name__ == "__main__":
    asyncio.run(purge())
