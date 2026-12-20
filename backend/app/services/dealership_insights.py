"""
Dealership insights (step A) — the data behind the manager + admin dashboards.

Every function here takes a `dealership_id` (or an already-validated user) and computes
a view over that dealership's data. The MANAGER routes call these with
`current_user.dealership_id` (never a request param — the hard rule in manager.py); the
ADMIN routes call the SAME functions with a path `dealership_id`. One implementation, two
front doors, so a manager and an admin can never see a dealership differently.

What is NEVER returned by anything here (leak rule, step A):
  - practice transcripts (`practice_turns`) — we never load that table.
  - appointment prep `notes` and `briefing_json` — loaded columns exclude them.

Score math (levels/progress/trend/weakest/team) lives in `practice_stats` (pure, unit
tested). This module only loads rows → plain dicts → hands them to practice_stats.

Time windows: COUNTS (sessions, completed, abandoned, preps, shares, tool use) follow the
selected window, default = this calendar month UTC. LEVELS and PROGRESS always use the
rep's FULL history, never the window.

NOTE (Python 3.9): Optional/List/Dict only, never `X | None` (CLAUDE.md #46).
NOTE (datetime): strip tzinfo on every DB-read datetime before math — prod timestamptz
columns read back aware, dev naive (CLAUDE.md #54/#55/#56).
"""
import json
import re
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from sqlalchemy import func
from sqlmodel import select

from app.models.appointment_prep import AppointmentPrep
from app.models.dealership import Dealership
from app.models.dealership_activity import DealershipActivityEvent
from app.models.dealership_inventory import DealershipInventory
from app.models.job import Job
from app.models.practice import PracticeSession
from app.models.user import User
from app.models.video_share import VideoShare, VideoShareEvent
from app.services import practice_stats
from app.services.s3 import create_presigned_download_url

VIDEO_RETENTION_DAYS = 90      # matches jobs._to_job_read / shares._video_expired
PRESIGN_EXPIRES = 604800       # 7 days, matches jobs.py
PRACTICE_MONTHLY_LIMIT = 30    # the add-on cap (practice_access.MONTHLY_LIMIT)
TOP_CARS_LIMIT = 25


# ── small helpers ─────────────────────────────────────────────
def _strip(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt


def _max(a: Optional[datetime], b: Optional[datetime]) -> Optional[datetime]:
    a, b = _strip(a), _strip(b)
    if a is None:
        return b
    if b is None:
        return a
    return a if a >= b else b


def month_window(now: Optional[datetime] = None) -> tuple:
    """Default window: first of this month 00:00 UTC → now. NAIVE-UTC."""
    now = now or datetime.utcnow()
    return datetime(now.year, now.month, 1), now


# Brands stored lowercase that must render all-caps, not Title-case ("bmw" → "BMW",
# not "Bmw"). Keyed by the lowercase form. A make with ANY capital letter already in
# it is trusted as stored (so a correctly-stored "BMW" is never mangled to "Bmw").
_ALLCAPS_MAKES = {"bmw": "BMW", "gmc": "GMC", "ram": "RAM", "mini": "MINI", "fiat": "FIAT"}


def _case_make(make: Optional[str]) -> str:
    """Normalize a car make's casing WITHOUT ever downcasing a stored capital.

    - empty → ""
    - any uppercase letter already present → returned exactly as stored
      (fixes `.title()` turning "BMW"→"Bmw", "GMC"→"Gmc"; also keeps "McLaren").
    - entirely lowercase → the all-caps map when known (bmw/gmc/ram/mini/fiat),
      otherwise title case ("kia"→"Kia", "chevrolet"→"Chevrolet").
    """
    make = (make or "").strip()
    if not make:
        return ""
    if make != make.lower():      # has at least one capital → trust it
        return make
    return _ALLCAPS_MAKES.get(make, make.title())


def _dedup_trim(model: str, trim: str) -> str:
    """Drop the trim entirely when ALL its tokens already appear in the model (whole-word,
    case-insensitive). Conservative: if even one trim token is absent from the model the
    trim is kept as-is, so ambiguous cases are never changed. Never mutates stored data."""
    if not trim:
        return trim
    model_tokens = set(re.findall(r'\w+', model.lower()))
    trim_tokens = re.findall(r'\w+', trim.lower())
    if not trim_tokens:
        return trim
    if all(t in model_tokens for t in trim_tokens):
        return ""
    return trim


def _inv_title(inv: DealershipInventory) -> str:
    make = _case_make(inv.make)
    trim = _dedup_trim((inv.model or "").strip(), (inv.trim or "").strip())
    parts = [
        str(inv.year or "").strip(),
        make,
        (inv.model or "").strip(),
        trim,
    ]
    return " ".join(p for p in parts if p) or (inv.vin or "Vehicle")


def _parse_scores(ps: PracticeSession) -> dict:
    if not ps.scores_json:
        return {}
    try:
        return json.loads(ps.scores_json) or {}
    except Exception:
        return {}


def _session_date(ps: PracticeSession) -> Optional[datetime]:
    return _strip(ps.ended_at) or _strip(ps.started_at)


def _is_valid_scored(ps: PracticeSession) -> bool:
    """A session usable for level/progress math: counted, completed, has scores."""
    return bool(ps.counted) and ps.status == "completed" and bool(ps.scores_json)


def _session_dict(ps: PracticeSession) -> dict:
    return {
        "date": _session_date(ps),
        "scenario": ps.scenario,
        "difficulty": ps.difficulty,
        "scores": _parse_scores(ps),
    }


def addon_state(dealership: Optional[Dealership]) -> dict:
    """Add-on fields for the practice overview header. Mirrors practice_access._addon_active."""
    now = datetime.utcnow()
    status = dealership.practice_addon_status if dealership else None
    cpe = _strip(dealership.practice_addon_current_period_end) if dealership else None
    has_addon = False
    if status == "active":
        has_addon = True
    elif status in ("cancelled", "past_due") and cpe is not None and now < cpe:
        has_addon = True
    return {
        "has_addon": has_addon,
        "practice_addon_status": status,
        "practice_addon_current_period_end": cpe,
        "monthly_limit": PRACTICE_MONTHLY_LIMIT,
    }


# ── member lookup ─────────────────────────────────────────────
async def dealership_members(session, dealership_id: int) -> List[User]:
    """All users in the dealership, ordered by name (for stable display)."""
    return (await session.exec(
        select(User).where(User.dealership_id == dealership_id).order_by(User.full_name)
    )).all()


# ── per-rep practice window counts (counted sessions started in window) ───────
async def _practice_window_counts(session, user_ids: List[int], since, until) -> Dict[int, dict]:
    out = {uid: {"sessions": 0, "completed": 0, "abandoned": 0} for uid in user_ids}
    if not user_ids:
        return out
    rows = (await session.exec(
        select(PracticeSession.user_id, PracticeSession.status, func.count())
        .where(
            PracticeSession.user_id.in_(user_ids),
            PracticeSession.counted.is_(True),
            PracticeSession.started_at >= since,
            PracticeSession.started_at < until,
        )
        .group_by(PracticeSession.user_id, PracticeSession.status)
    )).all()
    for uid, status, cnt in rows:
        b = out.setdefault(uid, {"sessions": 0, "completed": 0, "abandoned": 0})
        b["sessions"] += cnt
        if status == "completed":
            b["completed"] += cnt
        elif status == "abandoned":
            b["abandoned"] += cnt
    return out


async def _practice_lifetime_counted(session, user_ids: List[int]) -> Dict[int, int]:
    """Counted sessions lifetime per rep (any status) — for the free-taste "used of 3"
    display. Authoritative gate is resolve_practice_access; this mirrors its count."""
    out = {uid: 0 for uid in user_ids}
    if not user_ids:
        return out
    rows = (await session.exec(
        select(PracticeSession.user_id, func.count())
        .where(PracticeSession.user_id.in_(user_ids), PracticeSession.counted.is_(True))
        .group_by(PracticeSession.user_id)
    )).all()
    for uid, cnt in rows:
        out[uid] = cnt
    return out


async def _practice_used_this_month(session, user_ids: List[int]) -> Dict[int, int]:
    """Counted sessions started this calendar month (for used/30) — independent of the
    selected window, since the cap is a calendar-month cap (practice_access)."""
    out = {uid: 0 for uid in user_ids}
    if not user_ids:
        return out
    start, now = month_window()
    rows = (await session.exec(
        select(PracticeSession.user_id, func.count())
        .where(
            PracticeSession.user_id.in_(user_ids),
            PracticeSession.counted.is_(True),
            PracticeSession.started_at >= start,
        )
        .group_by(PracticeSession.user_id)
    )).all()
    for uid, cnt in rows:
        out[uid] = cnt
    return out


async def _rep_valid_sessions(session, user_ids: List[int]) -> Dict[int, List[dict]]:
    """Full-history valid (counted+completed+scored) sessions per rep → session dicts."""
    out: Dict[int, List[dict]] = {uid: [] for uid in user_ids}
    if not user_ids:
        return out
    rows = (await session.exec(
        select(PracticeSession).where(
            PracticeSession.user_id.in_(user_ids),
            PracticeSession.counted.is_(True),
            PracticeSession.status == "completed",
        )
    )).all()
    for ps in rows:
        if _is_valid_scored(ps):
            out.setdefault(ps.user_id, []).append(_session_dict(ps))
    return out


# ── per-rep share window stats ────────────────────────────────
async def _shares_window(session, user_ids: List[int], since, until) -> Dict[int, dict]:
    """{uid: {sent, opened, watched, open_rate, watch_rate}} for shares CREATED in window."""
    out = {uid: {"sent": 0, "opened": 0, "watched": 0, "open_rate": 0.0, "watch_rate": 0.0}
           for uid in user_ids}
    if not user_ids:
        return out
    shares = (await session.exec(
        select(VideoShare).where(
            VideoShare.user_id.in_(user_ids),
            VideoShare.created_at >= since,
            VideoShare.created_at < until,
        )
    )).all()
    if not shares:
        return out
    share_ids = [s.id for s in shares]
    events = (await session.exec(
        select(VideoShareEvent.share_id, VideoShareEvent.event_type)
        .where(VideoShareEvent.share_id.in_(share_ids))
    )).all()
    opened_ids, watched_ids = set(), set()
    for sid, etype in events:
        if etype == "watched":
            watched_ids.add(sid)
        elif etype == "opened":
            opened_ids.add(sid)
    per_user = {uid: {"sent": 0, "opened": 0, "watched": 0} for uid in user_ids}
    for s in shares:
        b = per_user.setdefault(s.user_id, {"sent": 0, "opened": 0, "watched": 0})
        b["sent"] += 1
        watched = s.id in watched_ids
        opened = watched or s.id in opened_ids   # a watch implies an open (autoplay)
        if opened:
            b["opened"] += 1
        if watched:
            b["watched"] += 1
    for uid, b in per_user.items():
        sent = b["sent"]
        out[uid] = {
            "sent": sent,
            "opened": b["opened"],
            "watched": b["watched"],
            "open_rate": round(b["opened"] / sent, 2) if sent else 0.0,
            "watch_rate": round(b["watched"] / sent, 2) if sent else 0.0,
        }
    return out


# ── last active across all sources ────────────────────────────
# Logic lives in user_activity.last_active_all_sources so both the team roster and
# the rep-detail header use ONE implementation and can't diverge (polish fix #1).
async def _last_active(session, user_ids: List[int]) -> Dict[int, Optional[datetime]]:
    from app.services.user_activity import last_active_all_sources
    return await last_active_all_sources(session, user_ids)


# ═══════════════════════════════════════════════════════════════
# PUBLIC: Team roster (page 1 — extends the existing roster additively)
# ═══════════════════════════════════════════════════════════════
async def team_roster(session, dealership_id: int, exclude_user_id: Optional[int],
                      since: datetime, until: datetime) -> dict:
    """
    Roster rows with the step-A columns added. Keeps the existing shape
    (generated/posted/sold all-time + last_active) and ADDS practice/videos/level.
    `exclude_user_id` is the manager (excluded from their own roster); None = include all.
    """
    from app.services.user_activity import event_counts

    members = await dealership_members(session, dealership_id)
    if exclude_user_id is not None:
        members = [u for u in members if u.id != exclude_user_id]
    user_ids = [u.id for u in members]

    counts = await event_counts(session, user_ids)                 # all-time generated/posted/sold
    pw = await _practice_window_counts(session, user_ids, since, until)
    used_month = await _practice_used_this_month(session, user_ids)
    valid = await _rep_valid_sessions(session, user_ids)
    shares = await _shares_window(session, user_ids, since, until)
    last = await _last_active(session, user_ids)

    dealership = await session.get(Dealership, dealership_id)
    addon = addon_state(dealership)

    team = []
    for u in members:
        rs = practice_stats.rep_stats(valid.get(u.id, []))
        team.append({
            "id": u.id,
            "full_name": u.full_name,
            "email": u.email,
            "role": u.role,
            "last_active": last.get(u.id),
            # existing (all-time) — unchanged shape
            "generated": counts[u.id]["generated"],
            "posted": counts[u.id]["posted"],
            "sold": counts[u.id]["sold"],
            # step A additions
            "practice_sessions": pw[u.id]["sessions"],
            "practice_used_this_month": used_month[u.id],
            "practice_limit": PRACTICE_MONTHLY_LIMIT,
            "overall_level": rs["overall_level"],
            "videos_sent": shares[u.id]["sent"],
            "open_rate": shares[u.id]["open_rate"],
            "watch_rate": shares[u.id]["watch_rate"],
        })

    return {
        "dealership_id": dealership_id,
        "count": len(team),
        "has_addon": addon["has_addon"],
        "practice_limit": PRACTICE_MONTHLY_LIMIT,
        "window": {"since": since.isoformat(), "until": until.isoformat()},
        "team": team,
    }


# ═══════════════════════════════════════════════════════════════
# PUBLIC: Practice overview (page 2)
# ═══════════════════════════════════════════════════════════════
async def practice_overview(session, dealership_id: int, exclude_user_id: Optional[int],
                            since: datetime, until: datetime) -> dict:
    members = await dealership_members(session, dealership_id)
    if exclude_user_id is not None:
        members = [u for u in members if u.id != exclude_user_id]
    user_ids = [u.id for u in members]

    pw = await _practice_window_counts(session, user_ids, since, until)
    used_month = await _practice_used_this_month(session, user_ids)
    lifetime = await _practice_lifetime_counted(session, user_ids)
    valid = await _rep_valid_sessions(session, user_ids)

    dealership = await session.get(Dealership, dealership_id)
    addon = addon_state(dealership)

    reps = []
    reps_stats = []
    for u in members:
        rs = practice_stats.rep_stats(valid.get(u.id, []))
        reps_stats.append(rs)
        # last practiced (across the rep's full valid history)
        last_practiced = None
        for s in valid.get(u.id, []):
            last_practiced = _max(last_practiced, s["date"])
        reps.append({
            "id": u.id,
            "full_name": u.full_name,
            "email": u.email,
            "sessions": pw[u.id]["sessions"],
            "completed": pw[u.id]["completed"],
            "abandoned": pw[u.id]["abandoned"],
            "used_this_month": used_month[u.id],
            "limit": PRACTICE_MONTHLY_LIMIT,
            # Free-taste state (no add-on): sessions used of 3, lifetime.
            "free_used": None if addon["has_addon"] else lifetime[u.id],
            "free_limit": None if addon["has_addon"] else 3,
            "overall_level": rs["overall_level"],
            "overall_progress": rs["overall_progress"],
            "weakest_skill": rs["weakest_skill"],
            "last_practiced": last_practiced,
        })

    team_levels = practice_stats.team_levels(reps_stats)
    # team weakest skill = lowest team skill level among the 5 skills that have one
    skill_levels = {k: team_levels[k] for k in practice_stats.SKILLS if team_levels[k] is not None}
    team_weakest = None
    if skill_levels:
        wk = min(skill_levels, key=lambda k: skill_levels[k])
        team_weakest = {"skill": wk, "level": skill_levels[wk]}

    return {
        "dealership_id": dealership_id,
        "window": {"since": since.isoformat(), "until": until.isoformat()},
        "addon": addon,
        "team_levels": team_levels,
        "team_weakest_skill": team_weakest,
        "reps": reps,
    }


# ═══════════════════════════════════════════════════════════════
# PUBLIC: Rep practice detail (rep-detail "Practice" tab)
# ═══════════════════════════════════════════════════════════════
async def rep_practice_detail(session, user: User) -> dict:
    """
    One rep's full practice profile: skill levels + progress + trend (full history),
    per-scenario breakdown, and a session list (date, scenario, difficulty, car, overall,
    the 5 skills, summary, the 2 tips). NO transcript (practice_turns never loaded).
    """
    # Full-history counted sessions (for the list we include counted ones even if not
    # scored, newest first; the stats only use the valid+scored subset).
    rows = (await session.exec(
        select(PracticeSession)
        .where(PracticeSession.user_id == user.id, PracticeSession.counted.is_(True))
        .order_by(PracticeSession.started_at.desc())
    )).all()

    valid = [_session_dict(ps) for ps in rows if _is_valid_scored(ps)]
    stats = practice_stats.rep_stats(valid)

    # Car titles for the sessions that reference inventory.
    inv_ids = {ps.inventory_id for ps in rows if ps.inventory_id}
    titles = {}
    if inv_ids:
        invs = (await session.exec(
            select(DealershipInventory).where(DealershipInventory.id.in_(list(inv_ids)))
        )).all()
        titles = {inv.id: _inv_title(inv) for inv in invs}

    sessions = []
    for ps in rows:
        scores = _parse_scores(ps)
        tips = []
        if ps.tips_json:
            try:
                tips = json.loads(ps.tips_json) or []
            except Exception:
                tips = []
        sessions.append({
            "id": ps.id,
            "date": _session_date(ps),
            "scenario": ps.scenario,
            "difficulty": ps.difficulty,
            "status": ps.status,
            "car": titles.get(ps.inventory_id),
            "overall": scores.get("overall"),
            "skills": {k: scores.get(k) for k in practice_stats.SKILLS},
            "summary": ps.summary,          # manager-safe (no quotes); NOT a transcript
            "tips": tips,
        })

    return {
        "user_id": user.id,
        "full_name": user.full_name,
        "email": user.email,
        "stats": stats,
        "sessions": sessions,
    }


# ═══════════════════════════════════════════════════════════════
# PUBLIC: Videos sent (page 3) — shares across the team
# ═══════════════════════════════════════════════════════════════
async def shares_list(session, dealership_id: int, since: datetime, until: datetime,
                      user_id: Optional[int] = None,
                      exclude_summary_user_id: Optional[int] = None) -> dict:
    """
    Every share link from the dealership's team in the window (created_at in window),
    newest first, + a per-rep summary. `user_id` narrows to one rep (used by the rep
    detail "Videos sent" tab). `exclude_summary_user_id` removes a user (the manager)
    from the per-rep summary tiles only — their share rows remain in the list. Shares
    are scoped via the rep's CURRENT dealership_id.
    """
    members = await dealership_members(session, dealership_id)
    members_by_id = {u.id: u for u in members}
    user_ids = list(members_by_id)
    if user_id is not None:
        user_ids = [user_id] if user_id in members_by_id else []

    if not user_ids:
        return {"dealership_id": dealership_id, "shares": [], "per_rep": [],
                "window": {"since": since.isoformat(), "until": until.isoformat()}}

    shares = (await session.exec(
        select(VideoShare)
        .where(
            VideoShare.user_id.in_(user_ids),
            VideoShare.created_at >= since,
            VideoShare.created_at < until,
        )
        .order_by(VideoShare.created_at.desc())
    )).all()

    # Events → open/watch counts per share.
    opens: Dict[int, int] = {}
    watches: Dict[int, int] = {}
    if shares:
        share_ids = [s.id for s in shares]
        evs = (await session.exec(
            select(VideoShareEvent.share_id, VideoShareEvent.event_type)
            .where(VideoShareEvent.share_id.in_(share_ids))
        )).all()
        for sid, etype in evs:
            if etype == "watched":
                watches[sid] = watches.get(sid, 0) + 1
            elif etype == "opened":
                opens[sid] = opens.get(sid, 0) + 1

    # Vehicle titles from the jobs behind the shares.
    job_titles = await _share_vehicle_titles(session, shares)

    now = datetime.utcnow()
    rows_out = []
    for s in shares:
        wc, oc = watches.get(s.id, 0), opens.get(s.id, 0)
        status = "watched" if wc > 0 else ("opened" if oc > 0 else "not_opened")
        expired = bool(s.revoked_at) or (_strip(s.expires_at) < now)
        rep = members_by_id.get(s.user_id)
        rows_out.append({
            "id": s.id,
            "rep_id": s.user_id,
            "rep_name": rep.full_name if rep else None,
            "customer_name": s.customer_name,
            "vehicle": job_titles.get(s.id, "your vehicle"),
            "sent": _strip(s.created_at),
            "expires": _strip(s.expires_at),
            "status": status,
            "watch_count": wc,
            "open_count": oc,
            "last_activity": _strip(s.last_event_at),
            "revoked": s.revoked_at is not None,
            "expired": expired,
        })

    # Per-rep summary (sent / open rate / watch rate), over the same windowed shares.
    # The manager is excluded from summary tiles (they may have their own shares, but
    # a manager showing as a "per-rep" row is confusing; their rows stay in the list).
    agg: Dict[int, dict] = {}
    for r in rows_out:
        b = agg.setdefault(r["rep_id"], {"sent": 0, "opened": 0, "watched": 0})
        b["sent"] += 1
        if r["status"] in ("opened", "watched"):
            b["opened"] += 1
        if r["status"] == "watched":
            b["watched"] += 1
    per_rep = []
    for uid in user_ids:
        if exclude_summary_user_id is not None and uid == exclude_summary_user_id:
            continue
        b = agg.get(uid, {"sent": 0, "opened": 0, "watched": 0})
        rep = members_by_id.get(uid)
        sent = b["sent"]
        per_rep.append({
            "rep_id": uid,
            "rep_name": rep.full_name if rep else None,
            "sent": sent,
            "open_rate": round(b["opened"] / sent, 2) if sent else 0.0,
            "watch_rate": round(b["watched"] / sent, 2) if sent else 0.0,
        })

    return {
        "dealership_id": dealership_id,
        "window": {"since": since.isoformat(), "until": until.isoformat()},
        "shares": rows_out,
        "per_rep": per_rep,
    }


async def _share_vehicle_titles(session, shares) -> Dict[int, str]:
    """{share_id: 'YYYY Make Model Trim'} from the job's decoded vehicle_data."""
    out: Dict[int, str] = {}
    job_ids = {s.job_id for s in shares}
    if not job_ids:
        return out
    jobs = (await session.exec(select(Job).where(Job.id.in_(list(job_ids))))).all()
    job_by_id = {j.id: j for j in jobs}
    for s in shares:
        j = job_by_id.get(s.job_id)
        vd = {}
        try:
            if j and j.vehicle_data:
                vd = json.loads(j.vehicle_data) or {}
        except Exception:
            vd = {}
        parts = [
            str(vd.get("year") or "").strip(),
            _case_make(vd.get("make")),   # same casing rule as _inv_title (no "BMW"→"Bmw")
            (vd.get("model") or "").strip(),
            (vd.get("trim") or "").strip(),
        ]
        out[s.id] = " ".join(p for p in parts if p).strip() or "your vehicle"
    return out


# ═══════════════════════════════════════════════════════════════
# PUBLIC: Play a shared video (fresh presigned URL, reuses jobs' rule)
# ═══════════════════════════════════════════════════════════════
async def share_video(session, share: VideoShare) -> dict:
    """Fresh presigned URL for a share's video, or video_expired. Reuses the SAME expiry
    rule + presign helper as GET /jobs/{id} — no second presign path."""
    job = await session.get(Job, share.job_id)
    if not job or not job.final_video_s3_key:
        return {"video_url": None, "video_expired": True}
    completed = _strip(job.completed_at)
    if completed is not None and (datetime.utcnow() - completed) > timedelta(days=VIDEO_RETENTION_DAYS):
        return {"video_url": None, "video_expired": True}
    try:
        url = create_presigned_download_url(job.final_video_s3_key, expires_in=PRESIGN_EXPIRES)
    except Exception as e:  # never 500 the dashboard over a signing hiccup
        print(f"[insights] presign failed for share {share.id}: {e}")
        return {"video_url": None, "video_expired": False, "error": "presign_failed"}
    return {"video_url": url, "video_expired": False, "expires_in": PRESIGN_EXPIRES}


# ═══════════════════════════════════════════════════════════════
# PUBLIC: Tools + preps for a rep (rep-detail "Tools" tab)
# ═══════════════════════════════════════════════════════════════
# Activity event_type → the tool-count key we surface.
_TOOL_EVENTS = {
    "inventory_search": "lookups",
    "car_detail_open": "cars_opened",
    "highlights_viewed": "talking_points_viewed",
    "copy_talking_points": "talking_points_copied",
    "alternatives_requested": "alternatives",
    "listing_link_clicked": "listing_clicks",
    "carfax_clicked": "carfax_clicks",
    "sticker_clicked": "sticker_clicks",
}


async def rep_tools(session, user: User, since: datetime, until: datetime) -> dict:
    """
    Tool-usage counts in the window + a prep list (customer name, cars, date, practiced).
    NEVER returns prep `notes`/`briefing_json` — those columns aren't selected.
    """
    counts = {v: 0 for v in _TOOL_EVENTS.values()}
    rows = (await session.exec(
        select(DealershipActivityEvent.event_type, func.count())
        .where(
            DealershipActivityEvent.user_id == user.id,
            DealershipActivityEvent.created_at >= since,
            DealershipActivityEvent.created_at < until,
        )
        .group_by(DealershipActivityEvent.event_type)
    )).all()
    for etype, cnt in rows:
        key = _TOOL_EVENTS.get(etype)
        if key:
            counts[key] += cnt

    # preps in window (count + list). Note: SELECT explicit columns — NOT notes/briefing.
    preps = (await session.exec(
        select(
            AppointmentPrep.id,
            AppointmentPrep.customer_name,
            AppointmentPrep.inventory_ids_json,
            AppointmentPrep.created_at,
        )
        .where(
            AppointmentPrep.user_id == user.id,
            AppointmentPrep.created_at >= since,
            AppointmentPrep.created_at < until,
        )
        .order_by(AppointmentPrep.created_at.desc())
    )).all()
    counts["preps"] = len(preps)

    # practice count in window (counted).
    practiced_count = (await session.exec(
        select(func.count(PracticeSession.id)).where(
            PracticeSession.user_id == user.id,
            PracticeSession.counted.is_(True),
            PracticeSession.started_at >= since,
            PracticeSession.started_at < until,
        )
    )).one()
    counts["practice"] = practiced_count

    # Which preps were practiced (practice_sessions.prep_id).
    prep_ids = [p[0] for p in preps]
    practiced_prep_ids = set()
    if prep_ids:
        pr = (await session.exec(
            select(PracticeSession.prep_id).where(PracticeSession.prep_id.in_(prep_ids))
        )).all()
        practiced_prep_ids = {pid for pid in pr if pid is not None}

    # Car titles for the preps.
    all_inv_ids = set()
    prep_car_ids = {}
    for pid, _name, inv_json, _created in preps:
        ids = []
        if inv_json:
            try:
                ids = [int(x) for x in (json.loads(inv_json) or [])]
            except Exception:
                ids = []
        prep_car_ids[pid] = ids
        all_inv_ids.update(ids)
    titles = {}
    if all_inv_ids:
        invs = (await session.exec(
            select(DealershipInventory).where(DealershipInventory.id.in_(list(all_inv_ids)))
        )).all()
        titles = {inv.id: _inv_title(inv) for inv in invs}

    prep_list = []
    for pid, name, _inv_json, created in preps:
        prep_list.append({
            "id": pid,
            "customer_name": name,
            "cars": [titles.get(cid, f"#{cid}") for cid in prep_car_ids.get(pid, [])],
            "date": _strip(created),
            "practiced": pid in practiced_prep_ids,
        })

    return {
        "user_id": user.id,
        "full_name": user.full_name,
        "window": {"since": since.isoformat(), "until": until.isoformat()},
        "counts": counts,
        "preps": prep_list,
    }


# ═══════════════════════════════════════════════════════════════
# PUBLIC: Most-viewed cars (page 5)
# ═══════════════════════════════════════════════════════════════
async def top_cars(session, dealership_id: int, since: datetime, until: datetime) -> dict:
    """
    Cars ranked by car_detail_open count + appearances in preps, in the window. Shows
    year/make/model/trim, stock #, price, condition, and whether still active.
    """
    # car_detail_open counts by inventory_id (dealership-scoped, windowed).
    opens_rows = (await session.exec(
        select(DealershipActivityEvent.inventory_id, func.count())
        .where(
            DealershipActivityEvent.dealership_id == dealership_id,
            DealershipActivityEvent.event_type == "car_detail_open",
            DealershipActivityEvent.inventory_id.is_not(None),
            DealershipActivityEvent.created_at >= since,
            DealershipActivityEvent.created_at < until,
        )
        .group_by(DealershipActivityEvent.inventory_id)
    )).all()
    opens = {inv_id: cnt for inv_id, cnt in opens_rows}

    # prep appearances by inventory_id (dealership-scoped, windowed).
    preps = (await session.exec(
        select(AppointmentPrep.inventory_ids_json).where(
            AppointmentPrep.dealership_id == dealership_id,
            AppointmentPrep.created_at >= since,
            AppointmentPrep.created_at < until,
        )
    )).all()
    prep_appearances: Dict[int, int] = {}
    for inv_json in preps:   # single-column select → scalars, not tuples
        if not inv_json:
            continue
        try:
            ids = [int(x) for x in (json.loads(inv_json) or [])]
        except Exception:
            ids = []
        for cid in ids:
            prep_appearances[cid] = prep_appearances.get(cid, 0) + 1

    inv_ids = set(opens) | set(prep_appearances)
    if not inv_ids:
        return {"dealership_id": dealership_id,
                "window": {"since": since.isoformat(), "until": until.isoformat()},
                "cars": []}

    invs = (await session.exec(
        select(DealershipInventory).where(DealershipInventory.id.in_(list(inv_ids)))
    )).all()
    inv_by_id = {inv.id: inv for inv in invs}

    cars = []
    for cid in inv_ids:
        inv = inv_by_id.get(cid)
        o = opens.get(cid, 0)
        p = prep_appearances.get(cid, 0)
        cars.append({
            "inventory_id": cid,
            "score": o + p,
            "detail_opens": o,
            "prep_appearances": p,
            "year": inv.year if inv else None,
            "make": inv.make if inv else None,
            "model": inv.model if inv else None,
            "trim": inv.trim if inv else None,
            "stock_number": inv.stock_number if inv else None,
            "price": inv.price if inv else None,
            "condition": inv.condition if inv else None,
            "active": (inv.status == "active") if inv else False,
        })
    cars.sort(key=lambda c: (c["score"], c["detail_opens"]), reverse=True)
    return {
        "dealership_id": dealership_id,
        "window": {"since": since.isoformat(), "until": until.isoformat()},
        "cars": cars[:TOP_CARS_LIMIT],
    }
