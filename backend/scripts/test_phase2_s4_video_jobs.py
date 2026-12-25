"""
Phase 2 — Session 4 test: video↔inventory link + make-a-video-from-inventory.

Calls the route handlers IN-PROCESS and DIRECTLY (not over HTTP), so:
  * POST /jobs' BackgroundTask (_run_pipeline) never fires — no Shotstack render,
    no Claude/ElevenLabs cost.
  * the photo classifier is monkeypatched — no real vision API call / photo fetch.
So this is safe to run repeatedly and is fully deterministic.

Covers:
  * create_job(inventory_id) fills VIN / price (approved advertised) / listing_url
    from the row and sets jobs.inventory_id
  * create_job(inventory_id) rejects a sold car (422 CAR_SOLD) and a cross-dealership
    car (404)
  * create_job(vin only) auto-links to an active inventory car by (dealership, VIN);
    a non-matching VIN leaves inventory_id NULL
  * create_job with neither VIN, listing_url nor inventory_id → 422
  * GET video-photos: recommended/all/groups ordering + 20 cap; sold → 422;
    cross-dealership → 404; no-photos → empty

REFUSES to run unless DATABASE_URL is localhost (never touches prod).
Run from orbitads/backend:  /usr/bin/python3 -m scripts.test_phase2_s4_video_jobs
"""
import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import dotenv_values  # noqa: E402
from fastapi import BackgroundTasks, HTTPException  # noqa: E402
from sqlmodel import select, delete  # noqa: E402

import importlib, pkgutil  # noqa: E402
import app.models as _models_pkg  # noqa: E402
for _m in pkgutil.iter_modules(_models_pkg.__path__):
    importlib.import_module(f"app.models.{_m.name}")

from app.core.database import AsyncSessionLocal  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.models.dealership import Dealership  # noqa: E402
from app.models.dealership_inventory import DealershipInventory  # noqa: E402
from app.models.inventory_import import InventoryImport  # noqa: E402
from app.models.dealership_activity import DealershipActivityEvent  # noqa: E402
from app.models.job import Job, JobCreate  # noqa: E402
from app.models.user import User  # noqa: E402
import json  # noqa: E402

from app.api.routes import jobs as jobs_route  # noqa: E402
from app.api.routes import inventory as inv_route  # noqa: E402

PASS = 0
FAIL = 0
LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(LOOP)


def arun(coro):
    return LOOP.run_until_complete(coro)


def ok(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        print(f"FAIL  {name}   {extra}")


DOMAIN = "s4test.example"
MGR = "s4-mgr@dealersorbit.test"
MGR_B = "s4-mgr-b@dealersorbit.test"
PW = "s4pass123"

# 17-char valid VINs (no I/O/Q).
V_ACTIVE = "5XYP5DGC9PG400001"
V_SOLD = "5XYP5DGC9PG400002"
V_CAP = "5XYP5DGC9PG400003"
V_NOPHOTO = "5XYP5DGC9PG400004"
V_OTHER = "5XYP5DGC9PG400005"   # belongs to dealership B
V_UNKNOWN = "5XYP5DGC9PG499999"  # matches no inventory row


async def seed():
    url = (dotenv_values(".env") or {}).get("DATABASE_URL", "")
    if "localhost" not in url and "127.0.0.1" not in url:
        raise SystemExit("REFUSING: DATABASE_URL is not localhost.")
    async with AsyncSessionLocal() as s:
        did_rows = (await s.exec(select(Dealership.id).where(
            Dealership.dealership_name.in_(["S4 Test Lot", "S4 Test Lot B"])))).all()
        for did in did_rows:
            # jobs.inventory_id FKs dealership_inventory → clear test jobs first.
            inv_ids = (await s.exec(select(DealershipInventory.id).where(
                DealershipInventory.dealership_id == did))).all()
            if inv_ids:
                await s.exec(delete(Job).where(Job.inventory_id.in_(inv_ids)))
            # Activity events (logged by video-photos) FK users → clear before users.
            await s.exec(delete(DealershipActivityEvent).where(
                DealershipActivityEvent.dealership_id == did))
            await s.exec(delete(DealershipInventory).where(DealershipInventory.dealership_id == did))
            await s.exec(delete(InventoryImport).where(InventoryImport.dealership_id == did))
        uids = (await s.exec(select(User.id).where(User.email.in_([MGR, MGR_B])))).all()
        for uid in uids:
            await s.exec(delete(Job).where(Job.user_id == uid))
            await s.exec(delete(DealershipActivityEvent).where(
                DealershipActivityEvent.user_id == uid))
        await s.exec(delete(User).where(User.email.in_([MGR, MGR_B])))
        for did in did_rows:
            await s.exec(delete(Dealership).where(Dealership.id == did))
        await s.commit()

        now = datetime.utcnow()
        d = Dealership(dealer_group="S4", dealership_name="S4 Test Lot",
                       pricing_approved=True, created_at=now)
        d2 = Dealership(dealer_group="S4", dealership_name="S4 Test Lot B", created_at=now)
        s.add(d); s.add(d2)
        await s.commit(); await s.refresh(d); await s.refresh(d2)

        def mk(email, did):
            return User(email=email, full_name=email, first_name="S4", last_name="Mgr",
                        hashed_password=hash_password(PW), is_active=True, is_verified=True,
                        role="manager", dealership_id=did, dealership_url=DOMAIN,
                        subscription_status="active", purchased_plan="dealership",
                        created_at=now, updated_at=now)
        mgr = mk(MGR, d.id)
        mgr_b = mk(MGR_B, d2.id)
        s.add(mgr); s.add(mgr_b)

        def car(vin, status, **kw):
            return DealershipInventory(
                dealership_id=d.id, vin=vin, status=status, condition="new",
                year=2026, make="Kia", model="Sportage", trim="LX",
                source="full_scan", created_at=now, updated_at=now,
                first_seen_at=now, last_seen_at=now, **kw)

        active = car(V_ACTIVE, "active", price=28500, stock_number="K1",
                     listing_url=f"https://{DOMAIN}/vehicle/{V_ACTIVE}",
                     photo_urls=json.dumps([
                         "https://x/ext_front.jpg", "https://x/ext_fl.jpg",
                         "https://x/int_seats.jpg", "https://x/ext_detail.jpg",
                         "https://x/junk.jpg"]))
        sold = car(V_SOLD, "sold", price=25000, sold_at=now, sold_reason="manual",
                   photo_urls=json.dumps(["https://x/a.jpg"]))
        cap = car(V_CAP, "active", price=31000,
                  photo_urls=json.dumps([f"https://x/seat{i}.jpg" for i in range(25)]))
        nophoto = car(V_NOPHOTO, "active", price=20000, photo_urls=None)
        s.add(active); s.add(sold); s.add(cap); s.add(nophoto)
        # Cross-dealership car (belongs to B).
        other = DealershipInventory(
            dealership_id=d2.id, vin=V_OTHER, status="active", condition="new",
            source="full_scan", created_at=now, updated_at=now,
            first_seen_at=now, last_seen_at=now, price=19000)
        s.add(other)
        await s.commit()
        for r in (active, sold, cap, nophoto, other, mgr, mgr_b):
            await s.refresh(r)
        return {
            "d": d.id, "d2": d2.id, "mgr": mgr, "mgr_b": mgr_b,
            "active": active.id, "sold": sold.id, "cap": cap.id,
            "nophoto": nophoto.id, "other": other.id,
        }


async def mk_job(current_user, **payload_kw):
    """Call create_job directly (BackgroundTask never fires) and return the Job."""
    payload = JobCreate(theme="family", **payload_kw)
    async with AsyncSessionLocal() as s:
        user = await s.get(User, current_user.id)
        bt = BackgroundTasks()
        return await jobs_route.create_job(
            payload=payload, background_tasks=bt, current_user=user, session=s,
        )


def expect_http(coro, code, name, code_in_detail=None):
    try:
        arun(coro)
        ok(name, False, "no HTTPException raised")
    except HTTPException as e:
        detail_ok = True
        if code_in_detail is not None:
            detail_ok = isinstance(e.detail, dict) and e.detail.get("code") == code_in_detail
        ok(name, e.status_code == code and detail_ok, f"status={e.status_code} detail={e.detail}")


def main():
    ids = arun(seed())
    mgr, mgr_b = ids["mgr"], ids["mgr_b"]
    print(f"seeded dealership={ids['d']} B={ids['d2']}")

    # ── Part 1: jobs.inventory_id linking ─────────────────────────
    # 1. explicit inventory_id fills VIN/price/listing + sets inventory_id
    job = arun(mk_job(mgr, inventory_id=ids["active"]))
    ok("explicit inventory_id → job.inventory_id set", job.inventory_id == ids["active"])
    ok("explicit → VIN from row", job.vin == V_ACTIVE, job.vin)
    ok("explicit → price = approved advertised ($28,500)", job.price == "$28,500", job.price)
    ok("explicit → listing_url from row",
       job.listing_url == f"https://{DOMAIN}/vehicle/{V_ACTIVE}", job.listing_url)

    # 2. explicit inventory_id of a SOLD car → 422 CAR_SOLD
    expect_http(mk_job(mgr, inventory_id=ids["sold"]), 422,
                "explicit sold car → 422 CAR_SOLD", code_in_detail="CAR_SOLD")

    # 3. explicit inventory_id of another dealership's car → 404
    expect_http(mk_job(mgr, inventory_id=ids["other"]), 404,
                "explicit cross-dealership car → 404")

    # 4. VIN only, matching an active inventory car → auto-linked
    job = arun(mk_job(mgr, vin=V_ACTIVE))
    ok("vin-only auto-link → inventory_id set", job.inventory_id == ids["active"])
    ok("vin-only → VIN preserved", job.vin == V_ACTIVE)
    # price NOT overwritten by the row on the auto-link path (extension supplies it)
    ok("vin-only → price not forced from row", job.price is None, job.price)

    # 4b. VIN only but lowercase still matches (stored uppercase)
    job = arun(mk_job(mgr, vin=V_ACTIVE.lower()))
    ok("vin-only lowercase auto-link", job.inventory_id == ids["active"])

    # 5. VIN only, no matching inventory car → inventory_id NULL
    job = arun(mk_job(mgr, vin=V_UNKNOWN))
    ok("vin-only no match → inventory_id NULL", job.inventory_id is None)

    # 6. neither inventory_id nor vin nor listing_url → 422
    expect_http(mk_job(mgr), 422, "no vin/listing/inventory → 422")

    # ── Part 2: GET video-photos ──────────────────────────────────
    # Monkeypatch the classifier so no real vision call / photo fetch happens.
    _LABELS = {
        "https://x/ext_front.jpg": "exterior_front",
        "https://x/ext_fl.jpg": "exterior_front_left",
        "https://x/int_seats.jpg": "interior_seats",
        "https://x/ext_detail.jpg": "exterior_detail",
        "https://x/junk.jpg": "other",
    }

    async def fake_classify(photo_urls, max_photos=30, concurrency=3, user_id=None):
        out = []
        for u in photo_urls[:max_photos]:
            out.append({"url": u, "label": _LABELS.get(u, "interior_seats")})
        return out

    inv_route.classify_photos_batch = fake_classify

    async def video_photos(user, inv_id):
        async with AsyncSessionLocal() as s:
            u = await s.get(User, user.id)
            return await inv_route.get_video_photos(inventory_id=inv_id, current_user=u, session=s)

    res = arun(video_photos(mgr, ids["active"]))
    g = res["groups"]
    # exterior: hero (front_left) leads, then straight front (walkaround order)
    ok("video-photos exterior hero-led",
       g["exterior"] == ["https://x/ext_fl.jpg", "https://x/ext_front.jpg"], g["exterior"])
    ok("video-photos interior", g["interior"] == ["https://x/int_seats.jpg"], g["interior"])
    ok("video-photos additional (exterior_detail)",
       g["additional"] == ["https://x/ext_detail.jpg"], g["additional"])
    ok("video-photos other grouped", g["other"] == ["https://x/junk.jpg"], g["other"])
    ok("video-photos all = exterior+interior+additional (no junk)",
       res["all"] == ["https://x/ext_fl.jpg", "https://x/ext_front.jpg",
                      "https://x/int_seats.jpg", "https://x/ext_detail.jpg"], res["all"])
    ok("video-photos recommended == all (under cap)", res["recommended"] == res["all"])
    ok("video-photos junk excluded from all", "https://x/junk.jpg" not in res["all"])

    # 20 cap
    res = arun(video_photos(mgr, ids["cap"]))
    ok("video-photos recommended capped at 20", len(res["recommended"]) == 20,
       len(res["recommended"]))
    ok("video-photos all keeps all 25 usable", len(res["all"]) == 25, len(res["all"]))
    ok("video-photos recommended == all[:20]", res["recommended"] == res["all"][:20])

    # no photos → empty
    res = arun(video_photos(mgr, ids["nophoto"]))
    ok("video-photos no-photos → empty recommended/all",
       res["recommended"] == [] and res["all"] == [])

    # sold car → 422 CAR_SOLD
    expect_http(video_photos(mgr, ids["sold"]), 422,
                "video-photos sold → 422 CAR_SOLD", code_in_detail="CAR_SOLD")

    # cross-dealership (manager of A asking for B's car id) → 404
    expect_http(video_photos(mgr, ids["other"]), 404,
                "video-photos cross-dealership → 404")

    print(f"\n==== {PASS} passed, {FAIL} failed ====")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
