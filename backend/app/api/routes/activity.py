"""
Client-only activity events (step 4).

prefix: /dealership  (mounted under /api/v1)
  POST /dealership/activity   record an allow-listed client-side click

Most activity is written SERVER-SIDE inside the real endpoints (see
app/services/activity_log.py). This endpoint is only for a small ALLOW-LIST of
clicks we can't observe server-side (e.g. the rep clicked a Carfax link or copied
talking points). Anything not on the allow-list → 422.

Rate-limited (a client could spam it), so this route follows bugs #70/#71:
  - NO `from __future__ import annotations` in this file
  - `session: AsyncSession = Depends(get_session)` (not Annotated) on the limited route
  - `request: Request` is the first parameter (slowapi needs it)
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from typing import Optional
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.database import get_session
from app.core.dealership_access import require_dealership_member
from app.core.rate_limit import limiter
from app.services.activity_log import ALLOWED_CLIENT_EVENTS, log_activity

router = APIRouter(prefix="/dealership", tags=["dealership-activity"])


class ActivityIn(BaseModel):
    event_type: str
    inventory_id: Optional[int] = None


@router.post("/activity", status_code=204)
@limiter.limit("120/minute")
async def post_activity(
    request: Request,
    payload: ActivityIn,
    current_user=Depends(require_dealership_member),
    session: AsyncSession = Depends(get_session),
):
    event_type = (payload.event_type or "").strip()
    if event_type not in ALLOWED_CLIENT_EVENTS:
        raise HTTPException(422, detail={"code": "EVENT_NOT_ALLOWED", "event_type": event_type})
    await log_activity(
        current_user, event_type, inventory_id=payload.inventory_id,
    )
    # 204 No Content
