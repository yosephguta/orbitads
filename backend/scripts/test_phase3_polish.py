"""
Phase-3 polish tests — items 3, 7, 8 (2026-12-29).

Runs the service functions IN-PROCESS and DIRECTLY (not over HTTP), with send_push
monkeypatched to a counter, so there's no Expo call / no cost and it's deterministic.

Covers:
  * item 7  partial stock-number search in query_inventory
            (exact ranks above prefix; prefix + substring both match)
  * item 8  _finalize_job never overwrites a webhook FAILED and never marks
            COMPLETED with no video file; the terminal push fires exactly once
  * item 3  one alert per customer view: watched pushes at once and cancels a held
            open; a bare open pushes "opened" only after the 90s hold; the cron's
            own watched-check supersedes a stray held open

REFUSES to run unless DATABASE_URL is localhost (never touches prod).
Run from orbitads/backend:  /usr/bin/python3 -m scripts.test_phase3_polish
"""
import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import importlib, pkgutil  # noqa: E402
import app.models as _models_pkg  # noqa: E402
for _m in pkgutil.iter_modules(_models_pkg.__path__):
    importlib.import_module(f"app.models.{_m.name}")

from dotenv import dotenv_values  # noqa: E402
from sqlmodel import select, delete  # noqa: E402

from app.core.database import AsyncSessionLocal  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.models.dealership import Dealership  # noqa: E402
from app.models.dealership_inventory import DealershipInventory  # noqa: E402
from app.models.user import User  # noqa: E402
from app.models.job import Job, JobStatus  # noqa: E402
from app.models.video_share import VideoShare, VideoShareEvent, PendingOpenedPush  # noqa: E402

import app.services.push as push_mod  # noqa: E402
from app.services import inventory_import as imp  # noqa: E402
from app.services import share_notify, share_push_cron  # noqa: E402
from app.api.routes import jobs as jobs_route  # noqa: E402

PASS = 0
FAIL = 0
LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(LOOP)

EMAIL = "p3polish@dealersorbit.test"
LOT = "P3 Polish Lot"
PW = "p3pass123"
TOKEN_PREFIX = "p3polish_"

# counter for the monkeypatched push
PUSHES = []


async def _fake_send_push(user_ids, title, body, data=None):
    PUSHES.append({"user_ids": list(user_ids), "title": title, "body": body, "data": data})
    return []


push_mod.send_push = _fake_send_push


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


# 17-char valid VINs (no I/O/Q).
VINS = [f"5XYP5DGC9PG70{str(i).zfill(4)}" for i in range(1, 7)]


async def cleanup(s):
    did = (await s.exec(select(Dealership.id).where(Dealership.dealership_name == LOT))).first()
    uid = (await s.exec(select(User.id).where(User.email == EMAIL))).first()
    share_ids = []
    if uid:
        share_ids = (await s.exec(select(VideoShare.id).where(VideoShare.user_id == uid))).all()
    if share_ids:
        await s.exec(delete(PendingOpenedPush).where(PendingOpenedPush.share_id.in_(share_ids)))
        await s.exec(delete(VideoShareEvent).where(VideoShareEvent.share_id.in_(share_ids)))
        await s.exec(delete(VideoShare).where(VideoShare.id.in_(share_ids)))
    if uid:
        await s.exec(delete(Job).where(Job.user_id == uid))
    if did:
        await s.exec(delete(DealershipInventory).where(DealershipInventory.dealership_id == did))
    if uid:
        await s.exec(delete(User).where(User.id == uid))
    if did:
        await s.exec(delete(Dealership).where(Dealership.id == did))
    await s.commit()


async def seed():
    url = (dotenv_values(".env") or {}).get("DATABASE_URL", "")
    if "localhost" not in url and "127.0.0.1" not in url:
        raise SystemExit("REFUSING: DATABASE_URL is not localhost.")
    async with AsyncSessionLocal() as s:
        await cleanup(s)
        now = datetime.utcnow()
        lot = Dealership(dealership_name=LOT, dealer_group="P3 Polish Group", created_at=now)
        s.add(lot)
        await s.commit()
        await s.refresh(lot)
        user = User(
            email=EMAIL, hashed_password=hash_password(PW), full_name="P3 Polish",
            dealership_id=lot.id, role="manager", created_at=now,
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)

        # Inventory for the stock-search test.
        stocks = ["K70", "K70156A", "K70665", "A99999", "ZZZ70156"]
        for i, stk in enumerate(stocks):
            s.add(DealershipInventory(
                dealership_id=lot.id, vin=VINS[i], stock_number=stk,
                year=2024, make="Kia", model="Telluride", condition="used",
                status="active", price=30000,
                first_seen_at=now, last_seen_at=now, created_at=now, updated_at=now,
            ))
        await s.commit()
        return lot.id, user.id


# ── item 7: partial stock-number search ───────────────────────────────
async def test_stock_search(did):
    async with AsyncSessionLocal() as s:
        rows, _ = await imp.query_inventory(s, did, "K70", None, "active", 50, 0)
        stks = [r.stock_number for r in rows]
        ok("item7: 'K70' finds K70156A", "K70156A" in stks, stks)
        ok("item7: 'K70' finds K70665", "K70665" in stks, stks)
        ok("item7: 'K70' finds exact K70", "K70" in stks, stks)
        ok("item7: 'K70' excludes A99999", "A99999" not in stks, stks)
        ok("item7: exact 'K70' ranks first", stks and stks[0] == "K70", stks)

        rows, _ = await imp.query_inventory(s, did, "K70156", None, "active", 50, 0)
        stks = [r.stock_number for r in rows]
        ok("item7: prefix 'K70156' → K70156A", stks == ["K70156A"], stks)

        rows, _ = await imp.query_inventory(s, did, "70156", None, "active", 50, 0)
        stks = [r.stock_number for r in rows]
        ok("item7: substring '70156' → K70156A + ZZZ70156",
           set(stks) == {"K70156A", "ZZZ70156"}, stks)

        rows, _ = await imp.query_inventory(s, did, "A99999", None, "active", 50, 0)
        stks = [r.stock_number for r in rows]
        ok("item7: exact 'A99999' → A99999 only", stks == ["A99999"], stks)


# ── item 8: _finalize_job + single terminal push ──────────────────────
async def _mk_job(user_id, status, key=None, ready_sent=None):
    async with AsyncSessionLocal() as s:
        j = Job(user_id=user_id, theme="family", status=status,
                final_video_s3_key=key, ready_push_sent_at=ready_sent)
        s.add(j)
        await s.commit()
        await s.refresh(j)
        return j.id


async def _job_status(job_id):
    async with AsyncSessionLocal() as s:
        j = await s.get(Job, job_id)
        return j.status, j.final_video_s3_key


async def test_finalize(user_id):
    # already FAILED (webhook) → stays FAILED
    jid = await _mk_job(user_id, JobStatus.FAILED)
    out = await jobs_route._finalize_job(jid)
    st, _ = await _job_status(jid)
    ok("item8: webhook-FAILED stays FAILED", out == "already_failed" and st == JobStatus.FAILED, out)

    # ASSEMBLING + key → COMPLETED
    jid = await _mk_job(user_id, JobStatus.ASSEMBLING, key="videos/abc/final_ad.mp4")
    out = await jobs_route._finalize_job(jid)
    st, key = await _job_status(jid)
    ok("item8: with video key → COMPLETED", out == "completed" and st == JobStatus.COMPLETED, out)

    # ASSEMBLING + no key → FAILED (never COMPLETED without a file)
    jid = await _mk_job(user_id, JobStatus.ASSEMBLING, key=None)
    out = await jobs_route._finalize_job(jid)
    st, key = await _job_status(jid)
    ok("item8: no video key → FAILED (not COMPLETED)",
       out == "no_video" and st == JobStatus.FAILED and not key, (out, st))

    # The order of events: webhook FAILED (one failure push) → pipeline final block.
    PUSHES.clear()
    jid = await _mk_job(user_id, JobStatus.ASSEMBLING)
    await jobs_route._fail_job(jid, "Shotstack render failed", push=True)   # webhook path
    after_fail = len(PUSHES)
    out = await jobs_route._finalize_job(jid)                                # pipeline final block
    # pipeline would only push on 'completed'; here it's 'already_failed' → no push.
    second = await push_mod.maybe_send_job_push(jid, "ready")                # guard check
    st, _ = await _job_status(jid)
    ok("item8: webhook-fail then finalize → still FAILED", out == "already_failed" and st == JobStatus.FAILED, out)
    ok("item8: exactly one terminal push (the failure)",
       after_fail == 1 and len(PUSHES) == 1 and PUSHES[0]["title"] == "Video couldn't be made",
       [p["title"] for p in PUSHES])
    ok("item8: ready push guarded off after failure", second is False, second)


# ── item 3: one alert per customer view ───────────────────────────────
async def _mk_share(user_id, token):
    async with AsyncSessionLocal() as s:
        j = Job(user_id=user_id, theme="family", status=JobStatus.COMPLETED,
                final_video_s3_key="videos/x/final_ad.mp4", vehicle_data='{"year":2024,"make":"kia","model":"Telluride"}')
        s.add(j)
        await s.commit()
        await s.refresh(j)
        now = datetime.utcnow()
        sh = VideoShare(token=token, job_id=j.id, user_id=user_id, customer_name="Maria",
                        created_at=now, expires_at=now + timedelta(days=14))
        s.add(sh)
        await s.commit()
        await s.refresh(sh)
        return sh.id


async def _mk_event(share_id, etype, viewer):
    async with AsyncSessionLocal() as s:
        ev = VideoShareEvent(share_id=share_id, event_type=etype, viewer_id=viewer,
                             created_at=datetime.utcnow())
        s.add(ev)
        await s.commit()
        await s.refresh(ev)
        return ev


async def _force_pending_due(share_id):
    async with AsyncSessionLocal() as s:
        rows = (await s.exec(select(PendingOpenedPush).where(
            PendingOpenedPush.share_id == share_id, PendingOpenedPush.resolved_at.is_(None)))).all()
        for p in rows:
            p.due_at = datetime.utcnow() - timedelta(seconds=1)
            s.add(p)
        await s.commit()
        return len(rows)


async def test_one_alert_per_view(user_id):
    # Scenario A: open → watch within 90s → exactly one push (watched)
    PUSHES.clear()
    sid = await _mk_share(user_id, TOKEN_PREFIX + "A")
    e1 = await _mk_event(sid, "opened", "vA")
    await share_notify.notify_share_event(e1)
    ok("item3-A: open alone pushes nothing (held)", len(PUSHES) == 0, len(PUSHES))
    e2 = await _mk_event(sid, "watched", "vA")
    await share_notify.notify_share_event(e2)
    ok("item3-A: watched pushes immediately", len(PUSHES) == 1 and PUSHES[0]["title"] == "Video watched",
       [p["title"] for p in PUSHES])
    await _force_pending_due(sid)
    await share_push_cron.send_due_opened_pushes()
    ok("item3-A: cron sends no opened (held open was cancelled)", len(PUSHES) == 1, len(PUSHES))

    # Scenario B: open, no watch → exactly one push (opened) after the hold
    PUSHES.clear()
    sid = await _mk_share(user_id, TOKEN_PREFIX + "B")
    e3 = await _mk_event(sid, "opened", "vB")
    await share_notify.notify_share_event(e3)
    ok("item3-B: open alone pushes nothing yet", len(PUSHES) == 0, len(PUSHES))
    await _force_pending_due(sid)
    await share_push_cron.send_due_opened_pushes()
    ok("item3-B: cron sends exactly one opened after hold",
       len(PUSHES) == 1 and PUSHES[0]["title"] == "Video opened", [p["title"] for p in PUSHES])
    await share_push_cron.send_due_opened_pushes()
    ok("item3-B: re-running cron sends no duplicate", len(PUSHES) == 1, len(PUSHES))

    # Scenario C: cron safety net — a watched event supersedes a stray held open
    PUSHES.clear()
    sid = await _mk_share(user_id, TOKEN_PREFIX + "C")
    e4 = await _mk_event(sid, "opened", "vC")
    await share_notify.notify_share_event(e4)
    await _mk_event(sid, "watched", "vC")   # inserted WITHOUT notify (so pending not cancelled)
    await _force_pending_due(sid)
    await share_push_cron.send_due_opened_pushes()
    ok("item3-C: cron supersedes held open when a watch exists", len(PUSHES) == 0, len(PUSHES))


async def main():
    did, uid = await seed()
    try:
        await test_stock_search(did)
        await test_finalize(uid)
        await test_one_alert_per_view(uid)
    finally:
        async with AsyncSessionLocal() as s:
            await cleanup(s)
    print(f"\n{PASS} passed, {FAIL} failed")
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    arun(main())
