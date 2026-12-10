"""
One-off prod setup (2026-12-09): give the store-review account a dealership so
Chrome / Edge reviewers can test v2.2.0 (Dealership tab -> Lookup | Prep | Practice).

What it does (--apply):
  1. Finds or creates a separate dealership "DealersOrbit Store Review" so reviewer
     activity never shows up in JBA's numbers.
  2. Makes the reviewer account that dealership's MANAGER (users.role='manager'). It
     must be the manager: a salesperson only inherits access from a manager with an
     active Dealership plan. dealerships.manager_user_id is left empty on purpose so
     the Monday manager-report email never goes to the reviewer address.
  3. Turns the Practice add-on on for that dealership manually (no Stripe charge, no
     Stripe subscription, so no webhook can ever touch it). The reviewer gets 30
     sessions/month instead of 3 lifetime, so future reviews don't hit the paywall.
  4. Copies up to 5 active cars (3 new + 2 used, captured specs preferred) from the
     JBA dealership's inventory. Practice and Prep need a real car to start.
  5. Prints the same practice-access check the app uses (can_start, limits).

Dry run by default: prints the current state and what would change, writes nothing.

    cd ~/orbitads/backend
    /home/ubuntu/orbitads/venv/bin/python -m scripts.setup_store_review_dealership            # dry run
    /home/ubuntu/orbitads/venv/bin/python -m scripts.setup_store_review_dealership --apply    # write + verify

Options:
    --email EMAIL              reviewer account (default test@gmail.com)
    --source-dealership-id N   copy cars from this dealership instead of auto-finding JBA
    --rollback                 detach the reviewer (role -> --prev-role, dealership -> none)
                               and turn the review dealership's add-on off. Copied cars stay
                               (harmless, only visible to that dealership). Needs --apply to write.
    --prev-role ROLE           role to restore on rollback (default: the one the dry run printed
                               before setup; pass it explicitly, e.g. independent)

Safe to re-run: reuses the dealership, skips cars already copied (same VIN), and only
tops up to 5 active cars.
"""
import argparse
import asyncio
import os
from pathlib import Path

import asyncpg
from dotenv import load_dotenv

# Explicit path: find_dotenv() fails when python reads the script from stdin.
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

REVIEW_NAME = "DealersOrbit Store Review"
REVIEW_GROUP = "DealersOrbit"
ADDON_SUB_ID = "manual_store_review"   # not a Stripe id; no webhook will ever match it
TARGET_NEW, TARGET_USED, TARGET_TOTAL = 3, 2, 5

COPY_COLS = [
    "vin", "stock_number", "condition", "year", "make", "model", "trim",
    "body_style", "drivetrain", "fuel_type", "engine", "body_class",
    "specs_json", "specs_source", "specs_captured_at",
    "exterior_color", "interior_color", "mileage", "price",
    "listing_url", "photo_urls", "carfax_url", "vehicle_data",
]


async def find_user(conn, email):
    return await conn.fetchrow(
        "SELECT id, email, role, dealership_id, subscription_status, purchased_plan "
        "FROM users WHERE lower(email) = lower($1)", email)


async def find_jba(conn, source_id):
    if source_id:
        row = await conn.fetchrow(
            "SELECT id, dealership_name FROM dealerships WHERE id = $1", source_id)
        return [row] if row else []
    return await conn.fetch(
        "SELECT id, dealership_name FROM dealerships WHERE dealership_name ILIKE '%JBA%'")


async def pick_cars(conn, source_id, review_id):
    """Active priced cars from the source dealership, specs first, newest first,
    excluding VINs the review dealership already has."""
    async def pick(condition, limit):
        if limit <= 0:
            return []
        return await conn.fetch(
            f"""
            SELECT {", ".join(COPY_COLS)}
            FROM dealership_inventory s
            WHERE s.dealership_id = $1 AND s.status = 'active' AND s.price IS NOT NULL
              AND s.condition = $2
              AND ($3::int IS NULL OR NOT EXISTS (
                    SELECT 1 FROM dealership_inventory r
                    WHERE r.dealership_id = $3 AND r.vin = s.vin))
            ORDER BY (s.specs_json IS NULL), s.last_seen_at DESC
            LIMIT $4
            """, source_id, condition, review_id, limit)

    existing_new = existing_used = 0
    if review_id:
        counts = await conn.fetch(
            "SELECT condition, count(*) AS n FROM dealership_inventory "
            "WHERE dealership_id = $1 AND status = 'active' GROUP BY condition", review_id)
        for c in counts:
            if c["condition"] == "new":
                existing_new = c["n"]
            elif c["condition"] == "used":
                existing_used = c["n"]
    new = await pick("new", TARGET_NEW - existing_new)
    used = await pick("used", TARGET_USED - existing_used)
    cars = list(new) + list(used)
    # If one condition is short (e.g. no used cars), top up with the other.
    have = existing_new + existing_used + len(cars)
    if have < TARGET_TOTAL:
        vins = {c["vin"] for c in cars}
        extra = await pick("new", TARGET_NEW - existing_new + (TARGET_TOTAL - have)) + \
            await pick("used", TARGET_USED - existing_used + (TARGET_TOTAL - have))
        for c in extra:
            if have >= TARGET_TOTAL:
                break
            if c["vin"] not in vins:
                cars.append(c)
                vins.add(c["vin"])
                have += 1
    return cars, existing_new + existing_used


async def verify(email):
    # Same check the app runs for /auth/me and POST /practice/sessions.
    from sqlalchemy import func
    from sqlmodel import select
    from app.core.database import AsyncSessionLocal
    from app.models.user import User
    from app.services.entitlement import resolve_entitlement
    from app.services.practice_access import resolve_practice_access

    async with AsyncSessionLocal() as s:
        user = (await s.exec(select(User).where(func.lower(User.email) == email.lower()))).first()
        ent = await resolve_entitlement(user, s)
        acc = await resolve_practice_access(user, s)
    print("\n== Verify (same check the app uses)")
    print(f"   entitlement: {ent}")
    print(f"   practice:    {acc}")
    ok = ent["status"] == "active" and ent["plan"] == "dealership" and acc["can_start"] and acc["has_addon"]
    print("   RESULT:", "OK — reviewer can open the Dealership tab and start practice"
          if ok else "NOT OK — see values above")


async def main(args):
    conn = await asyncpg.connect(os.getenv("DATABASE_URL").replace("+asyncpg", ""))
    try:
        user = await find_user(conn, args.email)
        if not user:
            print(f"STOP: no user with email {args.email}")
            return
        print(f"== Reviewer: id={user['id']} email={user['email']} role={user['role']} "
              f"dealership_id={user['dealership_id']} status={user['subscription_status']} "
              f"plan={user['purchased_plan']}")
        if user["subscription_status"] != "active" or user["purchased_plan"] != "dealership":
            print("STOP: reviewer must have subscription_status='active' and purchased_plan='dealership' first")
            return

        review = await conn.fetchrow(
            "SELECT id, manager_user_id, practice_addon_status, practice_addon_subscription_id "
            "FROM dealerships WHERE dealership_name = $1", REVIEW_NAME)
        review_id = review["id"] if review else None

        # ── Rollback ────────────────────────────────────────────────
        if args.rollback:
            if not args.prev_role:
                print("STOP: pass --prev-role (the role the first dry run printed, e.g. independent)")
                return
            print(f"== Rollback: reviewer role -> {args.prev_role}, dealership_id -> NULL; "
                  f"review dealership {review_id}: manager_user_id -> NULL, add-on -> NULL")
            if not args.apply:
                print("DRY RUN — nothing written. Re-run with --apply to write.")
                return
            async with conn.transaction():
                await conn.execute(
                    "UPDATE users SET role = $1, dealership_id = NULL WHERE id = $2",
                    args.prev_role, user["id"])
                if review_id:
                    await conn.execute(
                        "UPDATE dealerships SET manager_user_id = NULL, practice_addon_status = NULL, "
                        "practice_addon_subscription_id = NULL, practice_addon_current_period_end = NULL "
                        "WHERE id = $1", review_id)
            print("DONE — rolled back.")
            return

        # ── Safety: don't pull the reviewer out of a real dealership ───
        if user["dealership_id"] and user["dealership_id"] != review_id:
            other = await conn.fetchrow(
                "SELECT id, dealership_name, manager_user_id FROM dealerships WHERE id = $1",
                user["dealership_id"])
            print(f"STOP: reviewer is already in dealership {other['id']} ({other['dealership_name']}). "
                  f"Moving it could leave that dealership without its manager/rep. "
                  f"Move it out by hand first, or tell the planning chat.")
            return

        # ── Source cars ─────────────────────────────────────────────
        jba = await find_jba(conn, args.source_dealership_id)
        if len(jba) != 1:
            print("STOP: expected exactly 1 source dealership, found:",
                  [(r["id"], r["dealership_name"]) for r in jba],
                  "— re-run with --source-dealership-id N")
            return
        source_id = jba[0]["id"]
        print(f"== Source dealership: {source_id} ({jba[0]['dealership_name']})")

        cars, already = await pick_cars(conn, source_id, review_id)

        print(f"== Review dealership: {'exists, id=' + str(review_id) if review_id else 'will be CREATED'} "
              f"({REVIEW_NAME})")
        if review:
            print(f"   current manager_user_id={review['manager_user_id']} "
                  f"addon={review['practice_addon_status']} sub={review['practice_addon_subscription_id']}")
            if review["manager_user_id"] not in (None, user["id"]):
                print(f"STOP: review dealership already has a different manager ({review['manager_user_id']})")
                return
        print(f"== Reviewer will become: role=manager, dealership_id={review_id or '<new>'}")
        if user["dealership_id"] == review_id and review_id is not None:
            print("   (already set up — for rollback use the role printed by the FIRST dry run, usually independent)")
        else:
            print(f"   (rollback later with: --rollback --prev-role {user['role']} --apply)")
        print(f"== Practice add-on: practice_addon_status='active', subscription_id='{ADDON_SUB_ID}' (no Stripe)")
        print(f"== Cars: {already} already in review dealership; copying {len(cars)}:")
        for c in cars:
            print(f"   {c['condition'] or '?':4} {c['year']} {c['make']} {c['model']} {c['trim'] or ''} "
                  f"| ${c['price']:,} | VIN {c['vin']} | specs={'yes' if c['specs_json'] else 'no'}")
        if already + len(cars) == 0:
            print("STOP: no active priced cars found in the source dealership")
            return

        if not args.apply:
            print("\nDRY RUN — nothing written. Re-run with --apply to write.")
            return

        async with conn.transaction():
            if not review_id:
                review_id = await conn.fetchval(
                    "INSERT INTO dealerships (dealer_group, dealership_name, location, created_at) "
                    "VALUES ($1, $2, $3, now() at time zone 'utc') RETURNING id",
                    REVIEW_GROUP, REVIEW_NAME, "Store review (test)")
                print(f"created dealership id={review_id}")
            # manager_user_id is deliberately left NULL: the Monday manager-report cron
            # emails dealerships.manager_user_id, and test@gmail.com is not our inbox.
            # Access doesn't need it (entitlement reads users.role == 'manager').
            await conn.execute(
                "UPDATE dealerships SET practice_addon_status = 'active', "
                "practice_addon_subscription_id = $1 WHERE id = $2",
                ADDON_SUB_ID, review_id)
            await conn.execute(
                "UPDATE users SET role = 'manager', dealership_id = $1 WHERE id = $2",
                review_id, user["id"])
            cols = COPY_COLS + ["dealership_id", "source", "status"]
            placeholders = ", ".join(f"${i}" for i in range(1, len(cols) + 1))
            for c in cars:
                vals = [c[k] for k in COPY_COLS] + [review_id, "review_copy", "active"]
                await conn.execute(
                    f"INSERT INTO dealership_inventory ({', '.join(cols)}) VALUES ({placeholders}) "
                    f"ON CONFLICT (dealership_id, vin) DO NOTHING", *vals)
        print(f"DONE — reviewer is manager of dealership {review_id}; {len(cars)} car(s) copied.")
    finally:
        await conn.close()

    if args.apply and not args.rollback:
        try:
            await verify(args.email)
        except Exception as e:  # setup is already committed; only the check failed
            print(f"\nVerify step failed ({type(e).__name__}: {e}). The setup above WAS written. "
                  "Re-run the dry run to see the state, or log in as the reviewer to check.")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--email", default="test@gmail.com")
    p.add_argument("--source-dealership-id", type=int, default=None)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--rollback", action="store_true")
    p.add_argument("--prev-role", default=None)
    asyncio.run(main(p.parse_args()))
