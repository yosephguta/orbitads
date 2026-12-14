"""
READ-ONLY diagnostic (2026-12-14): why did a dealership's Monday manager report have
no Practice / Videos-sent section? Writes nothing, sends no email.

    cd ~/orbitads/backend
    /home/ubuntu/orbitads/venv/bin/python -m scripts.diag_manager_report                      # JBA via test@dealersorbit.com
    /home/ubuntu/orbitads/venv/bin/python -m scripts.diag_manager_report --manager-email X     # another dealership's manager

Prints, for the manager's dealership:
  1. the dealership + Practice add-on state
  2. every staff member: role, plan, effective entitlement, practice access
  3. all practice sessions ever (who, when, counted, status, scored)
  4. the report's week window and which sessions/shares fall inside it
  5. what the email builder produces for that week (section lengths, no send)
"""
import argparse
import asyncio
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from sqlalchemy import func  # noqa: E402
from sqlmodel import select  # noqa: E402

from app.core.database import AsyncSessionLocal  # noqa: E402
from app.models.dealership import Dealership  # noqa: E402
from app.models.practice import PracticeSession  # noqa: E402
from app.models.user import User  # noqa: E402
from app.models.video_share import VideoShare  # noqa: E402
from app.services import dealership_insights as insights  # noqa: E402
from app.services.entitlement import resolve_entitlement  # noqa: E402
from app.services.practice_access import resolve_practice_access  # noqa: E402
from app.services import send_weekly_reports as swr  # noqa: E402


async def main(email: str):
    async with AsyncSessionLocal() as s:
        mgr = (await s.exec(select(User).where(func.lower(User.email) == email.lower()))).first()
        if not mgr:
            print(f"No user {email}")
            return
        print(f"== Manager: id={mgr.id} {mgr.email} role={mgr.role} dealership_id={mgr.dealership_id} "
              f"status={mgr.subscription_status} plan={mgr.purchased_plan}")
        if not mgr.dealership_id:
            print("Manager has no dealership_id — report would not run for them.")
            return

        d = await s.get(Dealership, mgr.dealership_id)
        print(f"== Dealership {d.id} '{d.dealership_name}': manager_user_id={d.manager_user_id} "
              f"addon_status={d.practice_addon_status} addon_period_end={d.practice_addon_current_period_end}")
        print(f"   addon_state(): {insights.addon_state(d)}")

        staff = (await s.exec(select(User).where(User.dealership_id == d.id))).all()
        print(f"\n== Staff ({len(staff)}):")
        for u in staff:
            ent = await resolve_entitlement(u, s)
            acc = await resolve_practice_access(u, s)
            print(f"   id={u.id} {u.email} role={u.role} own_status={u.subscription_status} own_plan={u.purchased_plan}")
            print(f"      effective={ent}")
            print(f"      practice can_start={acc['can_start']} reason={acc['reason']} has_addon={acc['has_addon']} "
                  f"free_remaining={acc['free_remaining']} used_this_month={acc['used_this_month']}")

        ids = [u.id for u in staff]
        name = {u.id: u.email for u in staff}
        sessions = (await s.exec(
            select(PracticeSession).where(PracticeSession.user_id.in_(ids)).order_by(PracticeSession.started_at)
        )).all() if ids else []
        print(f"\n== Practice sessions by these users, all time ({len(sessions)}):")
        for p in sessions:
            print(f"   #{p.id} {name.get(p.user_id)} started={p.started_at} dealership_id={p.dealership_id} "
                  f"scenario={p.scenario} counted={p.counted} status={p.status} scored={p.scores_json is not None}")

        week_start, week_end = swr.last_week_window()
        print(f"\n== Report window (last_week_window): {week_start} -> {week_end} (naive UTC)")
        in_win = [p for p in sessions if p.counted and week_start <= p.started_at.replace(tzinfo=None) < week_end]
        print(f"   counted sessions in window: {len(in_win)}")
        shares = (await s.exec(
            select(VideoShare).where(VideoShare.user_id.in_(ids),
                                     VideoShare.created_at >= week_start,
                                     VideoShare.created_at < week_end)
        )).all() if ids else []
        print(f"   shares created in window: {len(shares)}")
        for sh in shares:
            print(f"      share #{sh.id} by {name.get(sh.user_id)} customer='{sh.customer_name}' at {sh.created_at}")

        # The exact builder the cron used (minus the manager-exclusion the report itself applies, if any).
        report_staff = [u for u in staff]
        practice_html, shares_html = await swr._build_stepA_sections(s, d, report_staff, week_start, week_end)
        print(f"\n== Email builder output for this window: practice_html={len(practice_html)} chars, "
              f"shares_html={len(shares_html)} chars  (0 = section omitted)")
        print("   Rule: Practice shows only if add-on active OR a counted session in the window; "
              "Videos sent shows only if a share was created in the window.")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--manager-email", default="test@dealersorbit.com")
    asyncio.run(main(p.parse_args().manager_email))
