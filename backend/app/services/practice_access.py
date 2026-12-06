from __future__ import annotations

"""
Practice entitlement — who can start a sales-practice session, and how many.

Mirrors how `resolve_entitlement` computes plan inheritance on read:
  - A Dealership MEMBER (manager or an inheriting rep — same rule as
    `require_dealership_member`: effective status 'active' + plan 'dealership' +
    a dealership_id) whose DEALERSHIP has the Practice add-on active (or still in
    its paid period after a cancel) → 30 sessions per calendar month (UTC).
  - A Dealership member WITHOUT the add-on → 3 free sessions, lifetime (the taste).
  - A non-Dealership user → no access.

Session counts come from `practice_sessions` where `counted = true` (a session only
counts once the rep sends their first message — misclicks don't count).

Returned dict (all additive, surfaced in /auth/me and used by POST /practice/sessions):
  {has_addon, monthly_limit, used_this_month, free_remaining, can_start, reason}
  reason ∈ {None, 'PRACTICE_LIMIT', 'PRACTICE_REQUIRES_ADDON', 'NOT_DEALERSHIP'}
"""

from datetime import datetime

from sqlalchemy import func
from sqlmodel import select

from app.models.dealership import Dealership
from app.models.practice import PracticeSession
from app.services.entitlement import resolve_entitlement

MONTHLY_LIMIT = 30     # sessions per rep per calendar month with the add-on
FREE_LIFETIME = 3      # free sessions per rep, lifetime, without the add-on


def _strip(dt):
    """Prod timestamptz columns return aware datetimes; strip tzinfo for naive math (bug #54)."""
    if dt is not None and dt.tzinfo is not None:
        return dt.replace(tzinfo=None)
    return dt


def _month_start(now: datetime) -> datetime:
    return datetime(now.year, now.month, 1)


def _addon_active(dealership, now: datetime) -> bool:
    """True if the dealership's add-on is active, or cancelled/past_due but still
    inside its paid period (access continues until current_period_end)."""
    if dealership is None:
        return False
    st = dealership.practice_addon_status
    if st == "active":
        return True
    if st in ("cancelled", "past_due"):
        end = _strip(dealership.practice_addon_current_period_end)
        return end is not None and now < end
    return False


async def resolve_practice_access(user, session) -> dict:
    now = datetime.utcnow()
    result = {
        "has_addon": False,
        "monthly_limit": 0,
        "used_this_month": 0,
        "free_remaining": 0,
        "can_start": False,
        "reason": None,
    }

    # Must be an (effective) Dealership member — same rule as require_dealership_member.
    ent = await resolve_entitlement(user, session)
    is_member = (
        ent["status"] == "active"
        and ent["plan"] == "dealership"
        and user.dealership_id is not None
    )
    if not is_member:
        result["reason"] = "NOT_DEALERSHIP"
        return result

    dealership = await session.get(Dealership, user.dealership_id)
    has_addon = _addon_active(dealership, now)
    result["has_addon"] = has_addon
    result["monthly_limit"] = MONTHLY_LIMIT  # the add-on cap (shown in the UI either way)

    # Counts — only sessions that were actually started (counted=true).
    used_this_month = (await session.exec(
        select(func.count(PracticeSession.id)).where(
            PracticeSession.user_id == user.id,
            PracticeSession.counted.is_(True),
            PracticeSession.started_at >= _month_start(now),
        )
    )).one()
    lifetime = (await session.exec(
        select(func.count(PracticeSession.id)).where(
            PracticeSession.user_id == user.id,
            PracticeSession.counted.is_(True),
        )
    )).one()
    result["used_this_month"] = used_this_month
    result["free_remaining"] = max(0, FREE_LIFETIME - lifetime)

    if has_addon:
        if used_this_month < MONTHLY_LIMIT:
            result["can_start"] = True
        else:
            result["reason"] = "PRACTICE_LIMIT"
        return result

    # No add-on → the 3-session lifetime taste.
    if result["free_remaining"] > 0:
        result["can_start"] = True
    else:
        result["reason"] = "PRACTICE_REQUIRES_ADDON"
    return result
