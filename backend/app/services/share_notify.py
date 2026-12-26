"""
Share-event notification hook (step 3 → wired to mobile push in app phase 3).

`notify_share_event` is called once for every share view event that is actually
inserted (opened / watched), from POST /v/{token}/event. It looks up the share →
owning rep and sends a mobile push ("Maria watched your video of the 2026 Kia K4 EX").
The EXTENSION keeps polling GET /shares/events and showing its own Chrome
notification — this is additive; a rep with both gets both (acceptable, per the plan).

Dedupe: the event endpoint already drops a repeat (same share + viewer + type within
10 min), so a reload won't re-push. On top of that we apply the product's "watched
supersedes opened" rule cheaply: on an `opened` event we skip the push if the same
viewer already has a `watched` row on this share; a `watched` event always pushes.
Because the share page autoplays, real visits fire `watched` within ~3s, so a bare
"opened" push is the exception.

Best-effort and NEVER raises into the request path: the caller wraps this in
try/except, and this also swallows its own errors so a notification failure never
affects event recording or the viewer's 204.

NOTE: no slowapi here; this is a service, not a route. `from __future__` is fine.
"""
from __future__ import annotations


async def notify_share_event(event) -> None:
    """`event` is the inserted VideoShareEvent row. Send the owning rep a push."""
    try:
        etype = getattr(event, "event_type", None)
        if etype not in ("opened", "watched"):
            return

        from sqlmodel import select
        from app.core.database import AsyncSessionLocal
        from app.models.video_share import VideoShare, VideoShareEvent
        from app.models.job import Job
        from app.services.push import send_push, _job_car_title

        async with AsyncSessionLocal() as session:
            share = await session.get(VideoShare, event.share_id)
            if not share:
                return

            # "watched supersedes opened": don't push "opened" if this viewer already
            # watched this share.
            if etype == "opened":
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

            job = await session.get(Job, share.job_id)
            car = _job_car_title(job)
            user_id = share.user_id
            job_id = share.job_id
            customer = (share.customer_name or "Someone").strip() or "Someone"

        verb = "watched" if etype == "watched" else "opened"
        title = f"Video {verb}"
        body = f"{customer} {verb} your video of the {car}."
        data = {"type": "share_view", "share_id": event.share_id, "job_id": job_id}

        await send_push([user_id], title, body, data)
    except Exception as e:  # noqa: BLE001 — never raise into the request path
        print(f"[share_notify] push failed: {e}")
