"""
Held "opened" share-push cron (phase-3 polish, item 3 — 2026-12-29).

When a customer OPENS a share link but hasn't watched, `notify_share_event` does
NOT push; it inserts a PendingOpenedPush row with due_at = open + 90s. This job
runs every minute and sends each DUE held "opened" push — but only if that viewer
STILL hasn't watched the share. A `watched` event already pushed immediately and
marked the held row resolved='watched', so the common case (autoplay → watch in
~3s) sends exactly one "watched" alert and this cron does nothing. A bare open
with no watch notifies "opened" after the hold.

Restart-survivable: the hold lives in the DB, so a backend restart during the 90s
window loses nothing. Opens its own session; never raises out of `main`. Safe no-op
when there's nothing due or EXPO_ACCESS_TOKEN is unset (send_push skips).

Run every minute by cron (installed with a log redirect by the deploy script):
    /home/ubuntu/orbitads/venv/bin/python -m app.services.share_push_cron
"""
from datetime import datetime

import sqlalchemy as sa
from sqlmodel import select


async def send_due_opened_pushes() -> dict:
    """Send every due, still-unwatched held "opened" push. Returns a summary dict."""
    from app.core.database import AsyncSessionLocal
    from app.models.video_share import VideoShare, VideoShareEvent, PendingOpenedPush
    from app.models.job import Job
    from app.services.push import send_push, _job_car_title

    result = {"due": 0, "sent": 0, "superseded": 0, "gone": 0}
    now = datetime.utcnow()

    async with AsyncSessionLocal() as session:
        due = (await session.exec(
            select(PendingOpenedPush).where(
                PendingOpenedPush.resolved_at.is_(None),
                PendingOpenedPush.due_at <= now,
            )
        )).all()
        result["due"] = len(due)

        for p in due:
            # A watch (from any time) supersedes the held open — don't notify "opened".
            watched = (await session.exec(
                select(VideoShareEvent.id).where(
                    VideoShareEvent.share_id == p.share_id,
                    VideoShareEvent.viewer_id == p.viewer_id,
                    VideoShareEvent.event_type == "watched",
                ).limit(1)
            )).first()
            if watched:
                p.resolved_at = now
                p.resolution = "watched"
                session.add(p)
                result["superseded"] += 1
                continue

            share = await session.get(VideoShare, p.share_id)
            if not share:
                p.resolved_at = now
                p.resolution = "gone"
                session.add(p)
                result["gone"] += 1
                continue

            job = await session.get(Job, share.job_id)
            car = _job_car_title(job)
            customer = (share.customer_name or "Someone").strip() or "Someone"
            title = "Video opened"
            body = f"{customer} opened your video of the {car}."
            data = {"type": "share_view", "share_id": p.share_id, "job_id": share.job_id}

            await send_push([p.user_id], title, body, data)
            p.resolved_at = now
            p.resolution = "sent"
            session.add(p)
            result["sent"] += 1

        await session.commit()

    print(f"[share_push_cron] {result} (as of {now.isoformat()}Z)")
    return result


async def main() -> None:
    try:
        await send_due_opened_pushes()
    except Exception as e:  # noqa: BLE001 — a cron run must never crash loudly
        print(f"[share_push_cron] run failed: {e}")


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
