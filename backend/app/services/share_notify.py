"""
Share-event notification hook (step 3 → wired to mobile push in app phase 3;
"one alert per view" hold added in phase-3 polish, 2026-12-29).

`notify_share_event` is called once for every share view event that is actually
inserted (opened / watched), from POST /v/{token}/event. It looks up the share →
owning rep and arranges a mobile push ("Maria watched your video of the 2026 Kia
K4 EX"). The EXTENSION keeps polling GET /shares/events and showing its own Chrome
notification — this is additive; a rep with both gets both (acceptable, per the plan).

One alert per customer view (item 3):
  * `watched` → push IMMEDIATELY, and mark any held "opened" push for the same
    (share, viewer) resolved so the 90s cron won't also fire it.
  * `opened`  → do NOT push now. If the viewer already watched this share, skip
    entirely ("watched supersedes opened"). Otherwise insert a PendingOpenedPush
    row (due_at = now + 90s); the 1-minute cron (app/services/share_push_cron.py)
    sends it only if the viewer STILL hasn't watched by then. Because the share
    page autoplays, a real visit fires `watched` within ~3s, which cancels the
    held open — so the rep normally gets exactly one "watched" alert, and a bare
    "opened" (no watch) is the rare case that notifies after the hold.

Dedupe: the event endpoint already drops a repeat (same share + viewer + type
within 10 min), so a reload won't double-insert. The hold is a DB row (not an
in-process sleep), so it survives a backend restart.

Best-effort and NEVER raises into the request path: the caller wraps this in
try/except, and this also swallows its own errors so a notification failure never
affects event recording or the viewer's 204.

NOTE: no slowapi here; this is a service, not a route. `from __future__` is fine.
"""
from __future__ import annotations

from datetime import datetime, timedelta

OPENED_HOLD_SECONDS = 90  # keep in sync with shares.OPENED_GRACE_SECONDS


async def notify_share_event(event) -> None:
    """`event` is the inserted VideoShareEvent row. Push (watched) or hold (opened)."""
    try:
        etype = getattr(event, "event_type", None)
        if etype not in ("opened", "watched"):
            return

        import sqlalchemy as sa
        from sqlmodel import select
        from app.core.database import AsyncSessionLocal
        from app.models.video_share import VideoShare, VideoShareEvent, PendingOpenedPush
        from app.models.job import Job
        from app.services.push import send_push, _job_car_title

        async with AsyncSessionLocal() as session:
            share = await session.get(VideoShare, event.share_id)
            if not share:
                return
            now = datetime.utcnow()

            if etype == "opened":
                # Skip if this viewer already watched ("watched supersedes opened").
                prior_watch = (
                    await session.exec(
                        select(VideoShareEvent)
                        .where(
                            VideoShareEvent.share_id == event.share_id,
                            VideoShareEvent.viewer_id == event.viewer_id,
                            VideoShareEvent.event_type == "watched",
                        )
                        .limit(1)
                    )
                ).first()
                if prior_watch:
                    return
                # Hold the "opened" push for 90s (restart-survivable DB row). The
                # UNIQUE(event_id) makes a concurrent double-insert a no-op.
                session.add(PendingOpenedPush(
                    share_id=event.share_id,
                    event_id=event.id,
                    user_id=share.user_id,
                    viewer_id=event.viewer_id,
                    due_at=now + timedelta(seconds=OPENED_HOLD_SECONDS),
                    created_at=now,
                ))
                try:
                    await session.commit()
                except Exception as e:  # noqa: BLE001 — unique clash etc.; non-fatal
                    await session.rollback()
                    print(f"[share_notify] pending opened insert skipped: {e}")
                return

            # etype == "watched": cancel any held opened push for this viewer, then
            # push immediately.
            await session.exec(
                sa.update(PendingOpenedPush)
                .where(
                    PendingOpenedPush.share_id == event.share_id,
                    PendingOpenedPush.viewer_id == event.viewer_id,
                    PendingOpenedPush.resolved_at.is_(None),
                )
                .values(resolved_at=now, resolution="watched")
            )
            await session.commit()

            job = await session.get(Job, share.job_id)
            car = _job_car_title(job)
            user_id = share.user_id
            job_id = share.job_id
            customer = (share.customer_name or "Someone").strip() or "Someone"

        title = "Video watched"
        body = f"{customer} watched your video of the {car}."
        data = {"type": "share_view", "share_id": event.share_id, "job_id": job_id}
        await send_push([user_id], title, body, data)
    except Exception as e:  # noqa: BLE001 — never raise into the request path
        print(f"[share_notify] push failed: {e}")
