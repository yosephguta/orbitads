"""
Authenticated share endpoints (step 3, "Send video").

prefix: /shares  (mounted under /api/v1)
  POST   /shares                 create a per-customer share link
  GET    /shares?job_id=         list the user's shares for a job (+ status/counts)
  DELETE /shares/{id}            revoke a share
  GET    /shares/events          new notifiable view events for the extension poll

No slowapi limits here (the extension polls GET /shares/events on an alarm), so this
file is free to use Annotated deps. The public /v/* page + event endpoints live in
share_page.py (rate-limited; bugs #70/#71).
"""
import json
import secrets
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Annotated, List, Optional

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import get_settings
from app.core.database import get_session
from app.core.security import get_current_user
from app.core.middleware import require_active_subscription
from app.models.job import Job, JobStatus
from app.models.user import User
from app.models.video_share import (
    VideoShare,
    VideoShareEvent,
    ShareCreate,
    ShareCreateResponse,
    ShareRead,
)

router = APIRouter(prefix="/shares", tags=["shares"])

# Must match jobs.py _to_job_read: new videos are deleted by the S3 lifecycle 90
# days after completion, so a share can't outlive its video.
VIDEO_RETENTION_DAYS = 90
SHARE_TTL_DAYS = 14          # links expire 14 days after creation
OPENED_GRACE_SECONDS = 90    # delay notifying "opened" to see if a "watched" follows


def _video_expired(job: Job) -> bool:
    if not job.final_video_s3_key or job.completed_at is None:
        return False
    # Strip tzinfo before date math (bug #54): prod timestamptz reads back aware.
    age = datetime.utcnow() - job.completed_at.replace(tzinfo=None)
    return age > timedelta(days=VIDEO_RETENTION_DAYS)


def _vehicle_title(job: Optional[Job]) -> str:
    """Best-effort "2018 Chevrolet Tahoe LT" from the job's decoded vehicle_data."""
    vd = {}
    try:
        if job and job.vehicle_data:
            vd = json.loads(job.vehicle_data) or {}
    except Exception:
        vd = {}
    parts = [
        str(vd.get("year") or "").strip(),
        (vd.get("make") or "").title().strip(),
        (vd.get("model") or "").strip(),
        (vd.get("trim") or "").strip(),
    ]
    return " ".join(p for p in parts if p).strip() or "your vehicle"


def _share_url(token: str) -> str:
    return f"{get_settings().share_base_url.rstrip('/')}/v/{token}"


# ── Create a share link ───────────────────────────────────────
@router.post("", response_model=ShareCreateResponse)
async def create_share(
    payload: ShareCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
):
    # Entitlement gate — reuse the exact require_active_subscription logic
    # (trial/Pro/Elite/Dealership all allowed; dealership inheritance applied),
    # but surface the one code the extension's upgrade flow expects.
    try:
        await require_active_subscription(current_user=current_user, session=session)
    except HTTPException:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "SUBSCRIPTION_REQUIRED"},
        )

    name = (payload.customer_name or "").strip()
    if not (1 <= len(name) <= 100):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="customer_name must be 1–100 characters.",
        )

    job = await session.get(Job, payload.job_id)
    if not job or job.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found.")
    if job.status != JobStatus.COMPLETED:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Job is not completed.")
    if not job.final_video_s3_key:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="This job has no video (photos-only).")
    if _video_expired(job):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This video has expired (videos are kept 90 days).",
        )

    now = datetime.utcnow()
    share = VideoShare(
        token=secrets.token_urlsafe(16),
        job_id=job.id,
        user_id=current_user.id,
        customer_name=name,
        created_at=now,
        expires_at=now + timedelta(days=SHARE_TTL_DAYS),
    )
    session.add(share)
    await session.commit()
    await session.refresh(share)

    # Activity (dealership members only; no-op for independents — bug-safe helper).
    from app.services.activity_log import log_activity
    await log_activity(current_user, "share_created", ref_id=share.id, meta={"job_id": job.id})

    return ShareCreateResponse(
        id=share.id,
        token=share.token,
        url=_share_url(share.token),
        customer_name=share.customer_name,
        expires_at=share.expires_at,
        vehicle_title=_vehicle_title(job),
    )


# ── List shares for a job (with status + counts) ──────────────
@router.get("", response_model=List[ShareRead])
async def list_shares(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    job_id: int = Query(...),
):
    shares = (
        await session.exec(
            select(VideoShare)
            .where(VideoShare.job_id == job_id, VideoShare.user_id == current_user.id)
            .order_by(VideoShare.created_at.desc())
        )
    ).all()
    if not shares:
        return []

    share_ids = [s.id for s in shares]
    events = (
        await session.exec(
            select(VideoShareEvent).where(VideoShareEvent.share_id.in_(share_ids))
        )
    ).all()
    opens: dict = defaultdict(int)
    watches: dict = defaultdict(int)
    for e in events:
        if e.event_type == "watched":
            watches[e.share_id] += 1
        elif e.event_type == "opened":
            opens[e.share_id] += 1

    now = datetime.utcnow()
    out = []
    for s in shares:
        wc, oc = watches[s.id], opens[s.id]
        status_ = "watched" if wc > 0 else ("opened" if oc > 0 else "not_opened")
        expired = bool(s.revoked_at) or (s.expires_at.replace(tzinfo=None) < now)
        out.append(
            ShareRead(
                id=s.id,
                customer_name=s.customer_name,
                url=_share_url(s.token),
                created_at=s.created_at,
                expires_at=s.expires_at,
                expired=expired,
                status=status_,
                watch_count=wc,
                open_count=oc,
                last_event_at=s.last_event_at,
            )
        )
    return out


# ── New notifiable view events (extension poll) ───────────────
# NOTE: declared before DELETE /{share_id} for clarity (different method, no clash).
@router.get("/events")
async def share_events(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    after_id: Optional[int] = Query(None),
    limit: int = Query(50, ge=1, le=200),
):
    """Return the user's new notifiable events in id order, plus a `cursor`.

    - `watched` → returned immediately.
    - `opened`  → returned only once ≥90s have passed with NO `watched` from the same
      viewer on the same share (if a watch followed, the opened is never returned).
      Not-yet-eligible opens HOLD the cursor (we stop walking there) so nothing is
      skipped — they're reconsidered next poll. Worst case a `watched` sitting behind
      a pending open waits one extra poll; bounded and rare.
    - First call (no after_id) → `{events: [], cursor: <current max id>}` so a fresh
      login doesn't replay history.
    """
    if after_id is None:
        max_id = (await session.exec(select(sa.func.max(VideoShareEvent.id)))).one()
        return {"events": [], "cursor": int(max_id or 0)}

    rows = (
        await session.exec(
            select(VideoShareEvent, VideoShare)
            .join(VideoShare, VideoShareEvent.share_id == VideoShare.id)
            .where(VideoShare.user_id == current_user.id, VideoShareEvent.id > after_id)
            .order_by(VideoShareEvent.id.asc())
        )
    ).all()

    # Preload vehicle titles for the shares in this batch (one jobs query).
    job_ids = {sh.job_id for _, sh in rows}
    title_by_share: dict = {}
    if job_ids:
        jobs = (await session.exec(select(Job).where(Job.id.in_(job_ids)))).all()
        job_by_id = {j.id: j for j in jobs}
        for _, sh in rows:
            title_by_share[sh.id] = _vehicle_title(job_by_id.get(sh.job_id))

    # watched (share_id, viewer_id) → created_at list, for the opened-suppression check
    watched_times: dict = defaultdict(list)
    for ev, _ in rows:
        if ev.event_type == "watched":
            watched_times[(ev.share_id, ev.viewer_id)].append(ev.created_at.replace(tzinfo=None))

    now = datetime.utcnow()
    out = []
    cursor = after_id
    for ev, sh in rows:
        if len(out) >= limit:
            break

        if ev.event_type == "watched":
            out.append(_event_dto(ev, sh, title_by_share))
            cursor = ev.id
            continue

        # opened
        created = ev.created_at.replace(tzinfo=None)
        followed_by_watch = any(
            t >= created for t in watched_times.get((ev.share_id, ev.viewer_id), [])
        )
        if followed_by_watch:
            cursor = ev.id            # resolved — never notify this open
            continue
        if (now - created).total_seconds() >= OPENED_GRACE_SECONDS:
            out.append(_event_dto(ev, sh, title_by_share))
            cursor = ev.id
        else:
            break                     # pending — hold cursor; reconsider next poll

    return {"events": out, "cursor": cursor}


def _event_dto(ev: VideoShareEvent, sh: VideoShare, title_by_share: dict) -> dict:
    return {
        "id": ev.id,
        "share_id": ev.share_id,
        "customer_name": sh.customer_name,
        "vehicle_title": title_by_share.get(sh.id, "your vehicle"),
        "event_type": ev.event_type,
        "created_at": ev.created_at,
    }


# ── Revoke a share ────────────────────────────────────────────
@router.delete("/{share_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_share(
    share_id: int,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
):
    share = await session.get(VideoShare, share_id)
    if not share or share.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Share not found.")
    if share.revoked_at is None:
        share.revoked_at = datetime.utcnow()
        session.add(share)
        await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
