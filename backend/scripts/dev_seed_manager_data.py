"""
Dev seed data for the manager-visibility dashboards (step A).

Creates a self-contained "Dev Demo Dealership" with a manager + 4 reps and a realistic
spread of practice sessions, video shares + view events, activity events of every type,
and appointment preps — so every step-A route and the dashboard can be exercised locally.

REFUSES to run unless DATABASE_URL points at localhost/127.0.0.1 (never touches prod).

Usage (from orbitads/backend):
    python -m scripts.dev_seed_manager_data               # seed (add-on ACTIVE)
    python -m scripts.dev_seed_manager_data --no-addon    # seed with the add-on OFF (free-taste state)
    python -m scripts.dev_seed_manager_data --clear       # remove everything this script created
    python -m scripts.dev_seed_manager_data --source-dealership-id 15   # copy cars from a specific dealership

`--clear` is scoped to the demo dealership + the seed users (seed-*@dealersorbit.test) and
nothing else. Re-running after --clear works.

Leak-test canaries (used by the S1 test harness to prove transcripts/notes never leak):
    transcript:  ZZTRANSCRIPTLEAKCANARY   (in a practice_turns row)
    prep notes:  ZZNOTELEAKCANARY         (in appointment_preps.notes)
    briefing:    ZZBRIEFINGLEAKCANARY     (in appointment_preps.briefing_json)
"""
import argparse
import asyncio
import json
from datetime import datetime, timedelta

from dotenv import dotenv_values
from sqlmodel import select, delete

from app.core.database import AsyncSessionLocal
from app.core.security import hash_password

# Register EVERY model so SQLAlchemy can resolve cross-table FKs during flush
# (e.g. dealerships.platform_id → dealer_platforms). __init__.py is empty, so import
# all submodules explicitly.
import importlib
import pkgutil
import app.models as _models_pkg
for _m in pkgutil.iter_modules(_models_pkg.__path__):
    importlib.import_module(f"app.models.{_m.name}")

from app.models.appointment_prep import AppointmentPrep
from app.models.dealership import Dealership
from app.models.dealership_activity import DealershipActivityEvent
from app.models.dealership_inventory import DealershipInventory
from app.models.job import Job, JobStatus
from app.models.practice import PracticeSession, PracticeTurn
from app.models.user import User
from app.models.video_share import VideoShare, VideoShareEvent

DEMO_NAME = "Dev Demo Dealership"
DEMO_GROUP = "Dev Demo Group"
MANAGER_EMAIL = "seed-manager@dealersorbit.test"
REP_EMAILS = [f"seed-rep{i}@dealersorbit.test" for i in range(1, 5)]
ALL_SEED_EMAILS = [MANAGER_EMAIL] + REP_EMAILS
SEED_PASSWORD = "seedpass123"
ADDON_SUB_ID = "sub_SEED_practice_addon"

TRANSCRIPT_CANARY = "ZZTRANSCRIPTLEAKCANARY"
NOTE_CANARY = "ZZNOTELEAKCANARY"
BRIEFING_CANARY = "ZZBRIEFINGLEAKCANARY"

SKILLS = [
    "rapport_discovery", "product_knowledge_value", "objection_handling",
    "payment_conversation", "closing_next_step",
]
SCENARIOS = ["monthly_payment", "trade_in", "think_about_it", "competitor_price", "product_quiz"]
DIFFICULTIES = ["easy", "medium", "hard"]

NOW = datetime.utcnow()


def _assert_localhost():
    env = {k.upper(): v for k, v in dotenv_values(".env").items()}
    url = env.get("DATABASE_URL", "")
    if not ("localhost" in url or "127.0.0.1" in url):
        raise SystemExit(f"REFUSING TO RUN: DATABASE_URL is not localhost ({url!r}). This is a DEV-ONLY seed.")


def _scores(overall, skills_vals):
    d = {s: v for s, v in zip(SKILLS, skills_vals)}
    d["overall"] = overall
    return json.dumps(d)


# ── CLEAR ─────────────────────────────────────────────────────
async def clear(session):
    demo = (await session.exec(select(Dealership).where(Dealership.dealership_name == DEMO_NAME))).first()
    users = (await session.exec(select(User).where(User.email.in_(ALL_SEED_EMAILS)))).all()
    user_ids = [u.id for u in users]
    demo_id = demo.id if demo else None

    # Practice turns → sessions (scoped by seed users / demo dealership).
    if user_ids:
        sess_ids = [s.id for s in (await session.exec(
            select(PracticeSession).where(PracticeSession.user_id.in_(user_ids))
        )).all()]
        if sess_ids:
            await session.exec(delete(PracticeTurn).where(PracticeTurn.session_id.in_(sess_ids)))
        await session.exec(delete(PracticeSession).where(PracticeSession.user_id.in_(user_ids)))

        # Share events → shares.
        share_ids = [s.id for s in (await session.exec(
            select(VideoShare).where(VideoShare.user_id.in_(user_ids))
        )).all()]
        if share_ids:
            await session.exec(delete(VideoShareEvent).where(VideoShareEvent.share_id.in_(share_ids)))
        await session.exec(delete(VideoShare).where(VideoShare.user_id.in_(user_ids)))

        await session.exec(delete(Job).where(Job.user_id.in_(user_ids)))
        await session.exec(delete(AppointmentPrep).where(AppointmentPrep.user_id.in_(user_ids)))
        await session.exec(delete(DealershipActivityEvent).where(DealershipActivityEvent.user_id.in_(user_ids)))

    if demo_id:
        await session.exec(delete(DealershipActivityEvent).where(DealershipActivityEvent.dealership_id == demo_id))
        await session.exec(delete(DealershipInventory).where(DealershipInventory.dealership_id == demo_id))

    if user_ids:
        await session.exec(delete(User).where(User.id.in_(user_ids)))
    if demo:
        await session.delete(demo)

    await session.commit()
    print(f"[clear] removed demo dealership + {len(user_ids)} seed users and their data.")


# ── SEED ──────────────────────────────────────────────────────
async def seed(session, args):
    # Safety: refuse if it already exists (force a --clear first — keeps re-runs clean).
    existing = (await session.exec(select(Dealership).where(Dealership.dealership_name == DEMO_NAME))).first()
    if existing:
        raise SystemExit("Demo dealership already exists. Run with --clear first, then re-seed.")

    # Dealership (with / without the add-on).
    demo = Dealership(
        dealer_group=DEMO_GROUP,
        dealership_name=DEMO_NAME,
        location="Dev City, DV",
    )
    if not args.no_addon:
        demo.practice_addon_status = "active"
        demo.practice_addon_subscription_id = ADDON_SUB_ID
        demo.practice_addon_current_period_end = NOW + timedelta(days=20)
    session.add(demo)
    await session.flush()

    # Users: manager + 4 reps (active Dealership plan so they're members).
    def _mk_user(email, full_name, role):
        return User(
            email=email, full_name=full_name, first_name=full_name.split()[0],
            last_name=full_name.split()[-1], dealership_name=DEMO_NAME,
            is_active=True, is_verified=True, hashed_password=hash_password(SEED_PASSWORD),
            dealership_id=demo.id, role=role, subscription_status="active",
            purchased_plan="dealership", phone_number="4105551234",
            elevenlabs_voice_id="Gubgw9l4dtIoQA9YZHgx",
        )

    manager = _mk_user(MANAGER_EMAIL, "Morgan Manager", "manager")
    session.add(manager)
    await session.flush()
    demo.manager_user_id = manager.id

    rep_names = ["Riley Rising", "Flynn Flat", "Taylor Twosession", "Avery Absent"]
    reps = [_mk_user(REP_EMAILS[i], rep_names[i], "salesperson") for i in range(4)]
    for r in reps:
        session.add(r)
    await session.flush()
    rep1, rep2, rep3, rep4 = reps  # improving / flat / two-session / none

    # Copy ~8 cars from a source dealership.
    source_id = args.source_dealership_id
    if source_id is None:
        row = (await session.exec(
            select(DealershipInventory.dealership_id)
            .where(DealershipInventory.dealership_id != demo.id)
        )).first()
        source_id = row
    src_cars = (await session.exec(
        select(DealershipInventory).where(DealershipInventory.dealership_id == source_id).limit(8)
    )).all()
    if not src_cars:
        raise SystemExit(f"No source cars found (dealership {source_id}). Pass --source-dealership-id N.")
    cars = []
    for sc in src_cars:
        c = DealershipInventory(
            dealership_id=demo.id, vin=sc.vin, stock_number=sc.stock_number,
            condition=sc.condition, year=sc.year, make=sc.make, model=sc.model,
            trim=sc.trim, body_style=sc.body_style, price=sc.price, mileage=sc.mileage,
            listing_url=sc.listing_url, source="extension_sync", status="active",
            synced_by_user_id=rep1.id,
        )
        session.add(c)
        cars.append(c)
    await session.flush()
    print(f"[seed] copied {len(cars)} cars from dealership {source_id}.")

    # ── Practice history ─────────────────────────────────────
    def add_practice(user, day_ago, scenario, difficulty, overall, skills_vals,
                     status="completed", counted=True, inv=None, prep_id=None,
                     summary=None, tips=None, turn_canary=False):
        started = NOW - timedelta(days=day_ago, hours=2)
        ps = PracticeSession(
            user_id=user.id, dealership_id=demo.id,
            inventory_id=(inv.id if inv else None), prep_id=prep_id,
            scenario=scenario, difficulty=difficulty, language="en",
            status=status, counted=counted,
            rep_turns=(4 if counted else 0),
            started_at=started,
            first_message_at=(started + timedelta(minutes=1)) if counted else None,
            ended_at=(started + timedelta(minutes=6)) if status in ("completed", "abandoned") else None,
            created_at=started,
        )
        if status == "completed" and counted:
            ps.scores_json = _scores(overall, skills_vals)
            ps.summary = summary or f"Handled the {scenario.replace('_',' ')} scenario; solid rapport, work on closing."
            ps.tips_json = json.dumps(tips or ["Ask one more discovery question before quoting.",
                                               "Confirm the next step explicitly."])
        session.add(ps)
        return ps, started

    # rep1 — improving steadily, 12 completed sessions over ~58 days (overall 4.0 → 9.5).
    improving = [4.0, 4.5, 5.0, 5.0, 6.0, 6.5, 7.0, 7.5, 8.0, 8.5, 9.0, 9.5]
    for i, ov in enumerate(improving):
        day = 58 - i * 5
        sc = SCENARIOS[i % len(SCENARIOS)]
        diff = DIFFICULTIES[i % 3]
        # A couple of null skills (objection_handling not exercised early on).
        skills_vals = [ov, ov - 0.5, (None if i < 2 else ov), ov - 1.0, ov - 1.5]
        skills_vals = [None if (v is None) else max(1.0, min(10.0, round(v, 1))) for v in skills_vals]
        ps, started = add_practice(rep1, day, sc, diff, ov, skills_vals, inv=cars[i % len(cars)])
        if i == len(improving) - 1:  # latest session carries a transcript (canary + purge-after-30d)
            await session.flush()
            session.add(PracticeTurn(session_id=ps.id, idx=0, role="customer",
                                     text="I'm just looking, not ready to buy today.", created_at=started))
            session.add(PracticeTurn(session_id=ps.id, idx=1, role="rep", input_mode="voice",
                                     text=f"Totally understand — {TRANSCRIPT_CANARY} — what matters most to you?",
                                     created_at=started + timedelta(minutes=1)))
    # rep1 — one abandoned (counted) + one uncounted (misclick) → must be excluded from stats/counts.
    add_practice(rep1, 3, "trade_in", "medium", 0, [0]*5, status="abandoned", counted=True)
    add_practice(rep1, 2, "monthly_payment", "easy", 0, [0]*5, status="abandoned", counted=False)

    # rep2 — flat, 6 completed sessions (~6.5), mixed scenarios/difficulties.
    for i, ov in enumerate([6.0, 7.0, 6.5, 6.0, 7.0, 6.5]):
        day = 50 - i * 8
        skills_vals = [ov + 0.5, ov, ov - 0.5, ov, ov - 1.0]
        add_practice(rep2, day, SCENARIOS[(i + 2) % len(SCENARIOS)], DIFFICULTIES[i % 3], ov,
                     [max(1.0, min(10.0, v)) for v in skills_vals], inv=cars[(i + 1) % len(cars)])

    # rep3 — only 2 sessions ("not enough" state).
    add_practice(rep3, 20, "competitor_price", "hard", 5.0, [5, 5, 5, 5, 5], inv=cars[0])
    add_practice(rep3, 10, "think_about_it", "medium", 6.0, [6, 6, 6, 6, 6], inv=cars[1])

    # rep4 — none.

    await session.flush()

    # ── Appointment preps (some practiced) — notes/briefing carry PII canaries ──
    def add_prep(user, day_ago, customer, inv_ids, note_extra=""):
        created = NOW - timedelta(days=day_ago)
        briefing = {
            "per_car": [{"inventory_id": cid, "title": "car", "talking_points": []} for cid in inv_ids],
            "objections": [{"objection": "price", "response": BRIEFING_CANARY}],
            "discovery_questions": ["What's your timeline?"],
            "alternatives": [],
        }
        prep = AppointmentPrep(
            user_id=user.id, dealership_id=demo.id, customer_name=customer,
            inventory_ids_json=json.dumps(inv_ids), language="en",
            notes=f"{NOTE_CANARY} trade-in a 2019 Civic, budget $400/mo. {note_extra}",
            briefing_json=json.dumps(briefing), created_at=created,
        )
        session.add(prep)
        return prep

    prep1 = add_prep(rep1, 5, "John D.", [cars[0].id, cars[1].id])
    prep2 = add_prep(rep2, 6, "Sarah K.", [cars[2].id])
    add_prep(rep3, 4, "Mike R.", [cars[0].id])
    await session.flush()

    # One prep practiced (links prep → practice via prep_id).
    add_practice(rep2, 6, "appointment", "medium", 7.0, [7, 7, 7, 7, 7], inv=cars[2], prep_id=prep2.id,
                 summary="Appointment rehearsal: good discovery, confirm financing next.")

    # ── Video shares + jobs + events ─────────────────────────
    # Reuse a REAL dev video key if one exists (so the play route returns a working URL).
    real_key_row = (await session.exec(
        select(Job.final_video_s3_key).where(Job.final_video_s3_key.is_not(None))
    )).first()
    real_key = real_key_row or "videos/placeholder-seed/final_ad.mp4"

    def add_job(user, car, days_completed_ago, key):
        created = NOW - timedelta(days=days_completed_ago, hours=1)
        completed = NOW - timedelta(days=days_completed_ago)
        vd = {"year": car.year, "make": car.make, "model": car.model, "trim": car.trim or ""}
        j = Job(
            user_id=user.id, vin=car.vin, theme="classic", video_type="slideshow",
            language="en", status=JobStatus.COMPLETED, progress_pct=100,
            final_video_s3_key=key, final_video_url="https://example/placeholder.mp4",
            vehicle_data=json.dumps(vd), created_at=created, updated_at=completed,
            completed_at=completed,
        )
        session.add(j)
        return j

    def add_share(user, job, customer, days_ago, ttl_days=14, revoked=False):
        created = NOW - timedelta(days=days_ago)
        sh = VideoShare(
            token=f"seedtok{user.id}{job.id}{days_ago}", job_id=job.id, user_id=user.id,
            customer_name=customer, created_at=created, expires_at=created + timedelta(days=ttl_days),
            revoked_at=(NOW - timedelta(days=max(0, days_ago - 1))) if revoked else None,
        )
        session.add(sh)
        return sh, created

    def add_event(share, etype, when, viewer="viewerA"):
        session.add(VideoShareEvent(share_id=share.id, event_type=etype, viewer_id=viewer,
                                    created_at=when))

    # rep1: fresh job (within 90d, real key → play returns a URL).
    jobA = add_job(rep1, cars[0], 10, real_key)
    jobB = add_job(rep1, cars[1], 8, real_key)
    jobC = add_job(rep1, cars[2], 6, real_key)
    # rep2: one fresh job + one OLD job (completed >90d ago → play returns video_expired).
    jobD = add_job(rep2, cars[3], 5, real_key)
    jobE = add_job(rep2, cars[4], 100, "videos/old-expired-seed/final_ad.mp4")
    await session.flush()

    shA, cA = add_share(rep1, jobA, "Not-Opened Nancy", 9)                       # not opened
    shB, cB = add_share(rep1, jobB, "Opened Oliver", 7)                          # opened only
    shC, cC = add_share(rep1, jobC, "Watched Wendy", 5)                          # watched x3
    shD, cD = add_share(rep2, jobD, "Revoked Rhea", 4, revoked=True)             # revoked
    shE, cE = add_share(rep2, jobE, "Expired Ed", 20, ttl_days=14)              # share expired (created 20d ago, ttl 14)
    await session.flush()

    # events
    add_event(shB, "opened", cB + timedelta(hours=1))
    for k in range(3):
        add_event(shC, "opened", cC + timedelta(hours=1, minutes=k))
        add_event(shC, "watched", cC + timedelta(hours=1, minutes=k, seconds=10), viewer=f"viewer{k}")
    shC.last_event_at = cC + timedelta(hours=2)
    shB.last_event_at = cB + timedelta(hours=1)

    # ── Activity events of EVERY type ────────────────────────
    server_types = [
        "inventory_search", "car_detail_open", "highlights_viewed", "alternatives_requested",
        "specs_captured", "prep_created", "practice_started", "practice_counted",
        "practice_completed", "share_created",
    ]
    client_types = ["alternative_clicked", "listing_link_clicked", "carfax_clicked",
                    "sticker_clicked", "copy_talking_points"]
    base = NOW - timedelta(days=2)
    for i, et in enumerate(server_types + client_types):
        session.add(DealershipActivityEvent(
            user_id=rep1.id, dealership_id=demo.id, event_type=et,
            inventory_id=(cars[0].id if et in ("car_detail_open", "highlights_viewed", "specs_captured") else None),
            meta_json=json.dumps({"seed": True}), created_at=base + timedelta(minutes=i),
        ))
    # car_detail_open spread so top-cars has a ranking (car[0] most, then car[1], car[2]).
    open_counts = {0: 5, 1: 3, 2: 2, 3: 1}
    for idx, cnt in open_counts.items():
        for k in range(cnt):
            session.add(DealershipActivityEvent(
                user_id=(rep1.id if k % 2 == 0 else rep2.id), dealership_id=demo.id,
                event_type="car_detail_open", inventory_id=cars[idx].id,
                meta_json=None, created_at=NOW - timedelta(days=1, minutes=idx * 10 + k),
            ))

    await session.commit()

    print("\n=== Dev Demo Dealership seeded ===")
    print(f"  dealership_id : {demo.id}")
    print(f"  add-on        : {'OFF (--no-addon)' if args.no_addon else 'ACTIVE (ends in 20d)'}")
    print(f"  manager       : {MANAGER_EMAIL}  (id={manager.id})  password: {SEED_PASSWORD}")
    for r, nm in zip(reps, ["improving(12)", "flat(6)", "two-session(2)", "none(0)"]):
        print(f"  rep           : {r.email}  (id={r.id})  {nm}")
    print(f"  cars          : {len(cars)} (from dealership {source_id})")
    print(f"  canaries      : transcript={TRANSCRIPT_CANARY} note={NOTE_CANARY} briefing={BRIEFING_CANARY}")


async def main():
    parser = argparse.ArgumentParser(description="Seed dev manager-visibility demo data (localhost only).")
    parser.add_argument("--clear", action="store_true", help="Remove everything this script created.")
    parser.add_argument("--no-addon", action="store_true", help="Seed with the Practice add-on OFF.")
    parser.add_argument("--source-dealership-id", type=int, default=None,
                        help="Dealership to copy ~8 cars from (default: any dealership with inventory).")
    args = parser.parse_args()

    _assert_localhost()

    async with AsyncSessionLocal() as session:
        if args.clear:
            await clear(session)
        else:
            await seed(session, args)


if __name__ == "__main__":
    asyncio.run(main())
