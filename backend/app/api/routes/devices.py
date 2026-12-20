"""
Push-device registration for the mobile app (phase 1).

  POST   /devices/push-token  {token, platform, app_version}  — upsert for the
         current user; reassigns the token if it currently belongs to someone else
         (shared phone / new login) and re-enables a previously-disabled token.
  DELETE /devices/push-token  {token}                         — deregister (disable)
         the token; called on sign-out and when the rep turns alerts off.

Both require auth. A device is "deregistered" by setting `disabled_at` (not a hard
delete) — the unique `expo_push_token` row is preserved and `send_push` filters on
`disabled_at IS NULL`; a later POST re-enables it. Datetimes are naive UTC (#24).

NOTE (Python 3.9): Optional[...] from typing — never `X | None` (#46). No
`from __future__ import annotations` here (bug #71 hygiene for route files).
"""
from datetime import datetime
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession as SQLModelAsyncSession

from app.core.database import get_session
from app.core.security import get_current_user
from app.models.push_device import PushDevice
from app.models.user import User

router = APIRouter(prefix="/devices", tags=["devices"])

VALID_PLATFORMS = {"ios", "android"}


class PushTokenBody(BaseModel):
    token: str
    platform: str
    app_version: Optional[str] = None


class DeleteTokenBody(BaseModel):
    token: str


@router.post("/push-token")
async def register_push_token(
    payload: PushTokenBody,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[SQLModelAsyncSession, Depends(get_session)],
):
    token = (payload.token or "").strip()
    if not token:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="token is required.")
    platform = (payload.platform or "").strip().lower()
    if platform not in VALID_PLATFORMS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"platform must be one of {sorted(VALID_PLATFORMS)}.",
        )
    app_version = (payload.app_version or "").strip()[:20] or None
    now = datetime.utcnow()

    existing = (await session.exec(
        select(PushDevice).where(PushDevice.expo_push_token == token)
    )).first()

    if existing:
        # Reassign to the current user (covers a shared phone or a new login on the
        # same device) and re-enable if it had been disabled.
        existing.user_id = current_user.id
        existing.platform = platform
        existing.app_version = app_version
        existing.last_seen_at = now
        existing.disabled_at = None
        session.add(existing)
        await session.commit()
        await session.refresh(existing)
        device = existing
    else:
        device = PushDevice(
            user_id=current_user.id,
            expo_push_token=token,
            platform=platform,
            app_version=app_version,
            last_seen_at=now,
        )
        session.add(device)
        await session.commit()
        await session.refresh(device)

    return {
        "id": device.id,
        "platform": device.platform,
        "app_version": device.app_version,
        "registered": True,
    }


@router.delete("/push-token", status_code=status.HTTP_204_NO_CONTENT)
async def deregister_push_token(
    payload: DeleteTokenBody,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[SQLModelAsyncSession, Depends(get_session)],
):
    token = (payload.token or "").strip()
    if token:
        row = (await session.exec(
            select(PushDevice).where(PushDevice.expo_push_token == token)
        )).first()
        # Only the owner can deregister their own token. Unknown/other-owner → no-op
        # (still 204 — deregister is idempotent and never leaks).
        if row and row.user_id == current_user.id and row.disabled_at is None:
            row.disabled_at = datetime.utcnow()
            session.add(row)
            await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
