"""
Manager Dashboard routes (Part 4).

Mounted under /manager, gated by get_current_manager (app/core/security.py,
Part 1) — role must be 'manager' AND dealership_id must be set.

HARD RULE: every query here derives the dealership scope from
current_user.dealership_id. There is deliberately NO dealership_id path/query/
body param on any of these routes — a manager can only ever see their own
dealership. If a future edit adds a dealership_id parameter to one of these
handlers, that's the exact bug get_current_manager + this module exist to
prevent.

NOTE (Python 3.9): use Optional[...]/List[...] from typing in every annotation
FastAPI/Pydantic evaluates — never `X | None` (CLAUDE.md #46).
"""
from datetime import datetime, timedelta, timezone
from typing import Annotated, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession as SQLModelAsyncSession

from app.core.database import get_session
from app.core.security import get_current_manager
from app.models.ad_event import AdEvent
from app.models.listing import Listing
from app.models.user import User
from app.models.video_share import VideoShare
from app.services.weekly_report import get_user_weekly_stats
from app.services.user_activity import (
    POSTED_EVENTS,
    event_counts,
    last_active,
    get_user_activity,
    parse_dt,
)
from app.services import dealership_insights as insights

router = APIRouter(prefix="/manager", tags=["manager"])


def _window(since: Optional[str], until: Optional[str]) -> tuple:
    """Parse since/until (ISO → naive UTC) with the default window = this calendar month
    (UTC). Raises ValueError on bad input (callers translate to 422)."""
    s, u = parse_dt(since), parse_dt(until)
    ds, du = insights.month_window()
    return (s or ds), (u or du)


async def _require_member(session, dealership_id: int, user_id: int) -> User:
    """Return the target user IF they're in this dealership, else raise 404 (never 403 —
    a manager must not be able to probe for user ids outside their scope)."""
    target = await session.get(User, user_id)
    if not target or target.dealership_id != dealership_id:
        raise HTTPException(status_code=404, detail="User not found.")
    return target


# ── Helpers ───────────────────────────────────────────────────
# Per-user activity helpers (event_counts / last_active / mode / get_user_activity)
# live in app/services/user_activity.py — shared with the admin user-detail route
# so the two dashboards can't compute a salesperson differently.


def _current_week_window(now: Optional[datetime] = None) -> tuple:
    """
    Current (in-progress) week: this Monday 00:00 UTC → now. NAIVE-UTC, because
    these bind as filter params against AdEvent.created_at (CLAUDE.md #24/#56 —
    keep everything naive-UTC at the DB boundary). Mirrors the SHAPE of
    weekly_report.last_week_window (Monday-anchored) but for the live week, so
    the leaderboard is "this week so far" rather than last week's finalized
    email data.
    """
    today = now or datetime.utcnow()
    week_start = (today - timedelta(days=today.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return week_start, today


def _parse_since(since: str) -> datetime:
    """Parse a `since` ISO date/datetime → NAIVE-UTC (aware input converted to
    UTC then stripped). Same rule as admin._parse_since; kept local so the two
    modules don't cross-import route internals. Raises ValueError on bad input."""
    dt = datetime.fromisoformat(since)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


# ── STEP 1: Team roster ───────────────────────────────────────
@router.get("/team")
async def team_roster(
    session: Annotated[SQLModelAsyncSession, Depends(get_session)],
    manager: Annotated[User, Depends(get_current_manager)],
    since: Optional[str] = Query(default=None, description="ISO date; windows the practice/videos columns. Default = this calendar month (UTC)."),
    until: Optional[str] = Query(default=None, description="ISO date; end of the practice/videos window."),
):
    """
    The manager's salespeople + an activity snapshot each.

    Decision — the manager is EXCLUDED from their own roster. "Team roster" reads as
    the people you manage; listing yourself as a row in your own team table is confusing.

    Shape is ADDITIVE over the original roster: the existing generated/posted/sold
    (all-time) + last_active keys are preserved; step A adds practice_sessions,
    practice_used_this_month, overall_level, videos_sent, open_rate, watch_rate (the
    practice/videos counts follow the window; the level is full history). last_active is
    now the latest across ad events, activity events, practice, and shares.
    """
    try:
        s, u = _window(since, until)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="`since`/`until` must be ISO format, e.g. 2026-12-01.")
    # scope: from the token, never the request. Exclude the manager from their own roster.
    return await insights.team_roster(session, manager.dealership_id, manager.id, s, u)


# ── STEP 2: Per-salesperson activity detail ───────────────────
@router.get("/team/{user_id}")
async def team_member_detail(
    user_id: int,
    session: Annotated[SQLModelAsyncSession, Depends(get_session)],
    manager: Annotated[User, Depends(get_current_manager)],
    since: Optional[str] = Query(default=None, description="ISO date; filters the vehicle list to cars posted on/after this"),
    until: Optional[str] = Query(default=None, description="ISO date; filters the vehicle list to cars posted before this"),
):
    """
    Drill-down for one salesperson in the manager's dealership. Delegates the
    whole activity picture (counts, favorites, vehicle list) to the shared
    get_user_activity service so it's identical to the admin user-detail view.

    404 (not 403) when the user isn't in the manager's dealership — including
    when the user_id simply doesn't exist — so a manager can't probe for the
    existence of user ids outside their scope.

    `since`/`until` restrict the returned vehicle list to cars posted in that
    window (by fb_posted_at); the top-line counts stay all-time.
    """
    dealership_id = manager.dealership_id

    target = await session.get(User, user_id)
    if not target or target.dealership_id != dealership_id:
        raise HTTPException(status_code=404, detail="User not found.")

    try:
        since_dt, until_dt = parse_dt(since), parse_dt(until)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="`since`/`until` must be ISO format, e.g. 2026-08-01.",
        )

    return await get_user_activity(session, target, since_dt, until_dt)


# ── STEP 3: Live leaderboard ──────────────────────────────────
@router.get("/leaderboard")
async def leaderboard(
    session: Annotated[SQLModelAsyncSession, Depends(get_session)],
    manager: Annotated[User, Depends(get_current_manager)],
    since: Optional[str] = Query(
        default=None,
        description="ISO date; default = current week (this Monday 00:00 UTC → now)",
    ),
):
    """
    Live team leaderboard, scoped to the manager's dealership.

    Reuses weekly_report.get_user_weekly_stats and the SAME ranking key the
    Monday email uses (sort by total_posted desc — see
    weekly_report.format_manager_report_email), so the live and emailed
    leaderboards can't silently drift. The email is a fixed trailing Mon→Mon
    window; here `since` (default: the current in-progress week) keeps it live.

    Staff selection matches the email exactly (all Users in the dealership,
    via dealership_id) — that's the query shape the email ranks, so the manager
    themselves appears here if they have activity (intentional parity; the
    roster excludes self, this doesn't).
    """
    dealership_id = manager.dealership_id

    if since:
        try:
            week_start = _parse_since(since)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="`since` must be ISO format, e.g. 2026-08-01.",
            )
        week_end = datetime.utcnow()
    else:
        week_start, week_end = _current_week_window()

    staff = (
        await session.exec(select(User).where(User.dealership_id == dealership_id))
    ).all()

    ranked = []
    for member in staff:
        stats = await get_user_weekly_stats(
            session=session,
            user_id=member.id,
            week_start=week_start,
            week_end=week_end,
        )
        ranked.append({"user": member, "stats": stats})

    # Same sort key as format_manager_report_email(): total_posted desc.
    ranked.sort(key=lambda x: x["stats"]["total_posted"], reverse=True)

    return {
        "dealership_id": dealership_id,
        "week_start": week_start.isoformat(),
        "week_end": week_end.isoformat(),
        "since": since,
        "leaderboard": [
            {
                "rank": i + 1,
                "user_id": item["user"].id,
                "full_name": item["user"].full_name,
                "email": item["user"].email,
                "generated": item["stats"]["total_generated"],
                "posted": item["stats"]["total_posted"],
                "post_rate_pct": item["stats"]["post_rate_pct"],
                "sold": item["stats"]["vehicles_sold"],
            }
            for i, item in enumerate(ranked)
        ],
    }


# ── STEP 4: Vehicles posted vs sold ───────────────────────────
def _vehicle(listing: Listing) -> dict:
    return {
        "listing_id": listing.id,
        "year": listing.year,
        "make": listing.make,
        "model": listing.model,
        "price": listing.price,
    }


@router.get("/vehicles")
async def vehicles_posted_vs_sold(
    session: Annotated[SQLModelAsyncSession, Depends(get_session)],
    manager: Annotated[User, Depends(get_current_manager)],
):
    """
    Posted vs sold vehicles for the dealership.

    Sourced from the Listing table directly (Listing already carries the state:
    fb_posted/is_sold + their timestamps) — NOT derived from AdEvent, and no new
    column added (Listing's schema is outside Parts 1-3's scope). Scoped to
    listings whose user_id belongs to this dealership.

    Two disjoint buckets so a dashboard can show both:
      - posted  = fb_posted AND not is_sold  (live, not yet sold)
      - sold    = is_sold                     (regardless of post state)
    """
    dealership_id = manager.dealership_id

    user_ids = (
        await session.exec(
            select(User.id).where(User.dealership_id == dealership_id)
        )
    ).all()
    if not user_ids:
        return {
            "dealership_id": dealership_id,
            "posted_count": 0, "sold_count": 0,
            "posted": [], "sold": [],
        }

    listings = (
        await session.exec(select(Listing).where(Listing.user_id.in_(user_ids)))
    ).all()

    posted = [lst for lst in listings if lst.fb_posted and not lst.is_sold]
    sold = [lst for lst in listings if lst.is_sold]

    return {
        "dealership_id": dealership_id,
        "posted_count": len(posted),
        "sold_count": len(sold),
        "posted": [_vehicle(lst) for lst in posted],
        "sold": [_vehicle(lst) for lst in sold],
    }


# ── STEP A: Practice, Videos Sent, Tools, Top cars ────────────
# Every route derives scope from manager.dealership_id (hard rule). Rep-scoped routes
# 404 (not 403) when the user/share isn't in the manager's dealership. None of these
# return practice transcripts, prep notes, or briefing_json (leak rule).

@router.get("/practice")
async def practice_overview(
    session: Annotated[SQLModelAsyncSession, Depends(get_session)],
    manager: Annotated[User, Depends(get_current_manager)],
    since: Optional[str] = Query(default=None),
    until: Optional[str] = Query(default=None),
):
    """Team practice overview (add-on state, team skill levels, per-rep table). Levels/
    progress use full history; the session/completed/abandoned counts follow the window."""
    try:
        s, u = _window(since, until)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="`since`/`until` must be ISO format.")
    return await insights.practice_overview(session, manager.dealership_id, manager.id, s, u)


@router.get("/team/{user_id}/practice")
async def rep_practice(
    user_id: int,
    session: Annotated[SQLModelAsyncSession, Depends(get_session)],
    manager: Annotated[User, Depends(get_current_manager)],
):
    """One rep's practice profile: skill levels/progress/trend (full history), per-scenario
    breakdown, and a session list (no transcript)."""
    target = await _require_member(session, manager.dealership_id, user_id)
    return await insights.rep_practice_detail(session, target)


@router.get("/shares")
async def team_shares(
    session: Annotated[SQLModelAsyncSession, Depends(get_session)],
    manager: Annotated[User, Depends(get_current_manager)],
    since: Optional[str] = Query(default=None),
    until: Optional[str] = Query(default=None),
    user_id: Optional[int] = Query(default=None, description="Narrow to one rep (must be in the dealership)."),
):
    """Every share link from the team in the window (+ per-rep summary). `user_id` narrows
    to one rep's rows (the rep-detail 'Videos sent' tab)."""
    try:
        s, u = _window(since, until)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="`since`/`until` must be ISO format.")
    if user_id is not None:
        await _require_member(session, manager.dealership_id, user_id)
    return await insights.shares_list(
        session, manager.dealership_id, s, u,
        user_id=user_id,
        exclude_summary_user_id=manager.id,
    )


@router.get("/shares/{share_id}/video")
async def play_team_share(
    share_id: int,
    session: Annotated[SQLModelAsyncSession, Depends(get_session)],
    manager: Annotated[User, Depends(get_current_manager)],
):
    """Fresh presigned URL for a team share's video, or video_expired. 404 if the share
    isn't in the manager's dealership."""
    share = await session.get(VideoShare, share_id)
    if not share:
        raise HTTPException(status_code=404, detail="Share not found.")
    await _require_member(session, manager.dealership_id, share.user_id)
    return await insights.share_video(session, share)


@router.get("/team/{user_id}/tools")
async def rep_tools(
    user_id: int,
    session: Annotated[SQLModelAsyncSession, Depends(get_session)],
    manager: Annotated[User, Depends(get_current_manager)],
    since: Optional[str] = Query(default=None),
    until: Optional[str] = Query(default=None),
):
    """Tool-usage counts in the window + a prep list (customer, cars, date, practiced).
    Never returns prep notes or briefing."""
    try:
        s, u = _window(since, until)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="`since`/`until` must be ISO format.")
    target = await _require_member(session, manager.dealership_id, user_id)
    return await insights.rep_tools(session, target, s, u)


@router.get("/cars/top")
async def top_cars(
    session: Annotated[SQLModelAsyncSession, Depends(get_session)],
    manager: Annotated[User, Depends(get_current_manager)],
    since: Optional[str] = Query(default=None),
    until: Optional[str] = Query(default=None),
):
    """Most-viewed cars (car_detail_open + prep appearances) in the window."""
    try:
        s, u = _window(since, until)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="`since`/`until` must be ISO format.")
    return await insights.top_cars(session, manager.dealership_id, s, u)
