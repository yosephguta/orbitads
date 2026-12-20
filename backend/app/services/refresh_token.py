"""
Refresh-token logic for the mobile app (phase 1).

Access tokens stay short-lived + stateless (24h JWT). Refresh tokens are the
revocable half: stored as sha256 hashes in `app_refresh_tokens`, rotated on every
use, with reuse detection.

Rules:
  - issue:  raw = secrets.token_urlsafe(32); store sha256(raw); 60-day expiry.
  - rotate: a VALID token (found, not revoked, not already-replaced, not expired) is
            consumed — a NEW token is issued, the old one's `replaced_by_id` points at
            it, and expiry slides forward 60 days.
  - reuse:  presenting an already-replaced (or revoked) token revokes the WHOLE chain
            (walk forward via replaced_by_id) and fails → forces re-login.
  - logout / password reset: explicit revocation.

All datetimes are naive UTC (bug #24). The new columns are TIMESTAMP WITHOUT TIME
ZONE, so asyncpg reads them back naive; _strip() is defensive anyway (bug #54).

NOTE (Python 3.9): Optional[...]/Tuple[...] from typing — never `X | None` (#46).
"""
import hashlib
import secrets
from datetime import datetime, timedelta
from typing import Optional, Tuple

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession as SQLModelAsyncSession

from app.models.app_refresh_token import AppRefreshToken

REFRESH_TOKEN_TTL_DAYS = 60


def _hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _strip(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt


async def issue_refresh_token(
    session: SQLModelAsyncSession,
    user_id: int,
    device_label: Optional[str] = None,
) -> Tuple[str, AppRefreshToken]:
    """Create a new refresh token. Returns (raw_token, row). The raw token is only
    ever returned here — the DB keeps the sha256 hash."""
    raw = secrets.token_urlsafe(32)
    row = AppRefreshToken(
        user_id=user_id,
        token_hash=_hash_token(raw),
        device_label=(device_label.strip()[:100] if device_label else None),
        expires_at=datetime.utcnow() + timedelta(days=REFRESH_TOKEN_TTL_DAYS),
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return raw, row


async def _revoke_chain_from(session: SQLModelAsyncSession, row: AppRefreshToken) -> None:
    """Revoke `row` and every descendant in its rotation chain (walk replaced_by_id
    forward), so the active token at the end of the chain dies too. Commits once."""
    now = datetime.utcnow()
    seen = set()
    cur: Optional[AppRefreshToken] = row
    while cur is not None and cur.id not in seen:
        seen.add(cur.id)
        if cur.revoked_at is None:
            cur.revoked_at = now
            session.add(cur)
        nxt_id = cur.replaced_by_id
        cur = await session.get(AppRefreshToken, nxt_id) if nxt_id else None
    await session.commit()


async def rotate_refresh_token(
    session: SQLModelAsyncSession,
    raw_token: str,
) -> Tuple[Optional[Tuple[int, str, AppRefreshToken]], str]:
    """
    Validate + rotate a refresh token.

    Returns ((user_id, new_raw_token, new_row), "ok") on success, else (None, reason)
    where reason ∈ {"not_found", "revoked", "reuse", "expired"}. On "reuse"/"revoked"
    the whole chain is revoked as a side effect.
    """
    row = (await session.exec(
        select(AppRefreshToken).where(AppRefreshToken.token_hash == _hash_token(raw_token))
    )).first()
    if row is None:
        return None, "not_found"

    now = datetime.utcnow()

    if row.revoked_at is not None:
        # A revoked token presented again — ensure the chain is fully dead.
        await _revoke_chain_from(session, row)
        return None, "revoked"

    if row.replaced_by_id is not None:
        # REUSE: this token was already consumed by a prior rotation. Someone is
        # replaying an old token → revoke the entire chain (incl. the live token).
        await _revoke_chain_from(session, row)
        return None, "reuse"

    if _strip(row.expires_at) is not None and _strip(row.expires_at) < now:
        return None, "expired"

    # Valid, unused token → rotate.
    new_raw, new_row = await issue_refresh_token(session, row.user_id, row.device_label)
    row.replaced_by_id = new_row.id
    row.last_used_at = now
    session.add(row)
    await session.commit()
    return (row.user_id, new_raw, new_row), "ok"


async def revoke_refresh_token(session: SQLModelAsyncSession, raw_token: str) -> bool:
    """Revoke a single refresh token by its raw value (logout). No-op if unknown or
    already revoked. Returns True if a row was revoked."""
    row = (await session.exec(
        select(AppRefreshToken).where(AppRefreshToken.token_hash == _hash_token(raw_token))
    )).first()
    if row is None or row.revoked_at is not None:
        return False
    row.revoked_at = datetime.utcnow()
    session.add(row)
    await session.commit()
    return True


async def revoke_all_for_user(session: SQLModelAsyncSession, user_id: int) -> int:
    """Revoke every live refresh token for a user (password reset / change). Returns
    the count revoked."""
    rows = (await session.exec(
        select(AppRefreshToken).where(
            AppRefreshToken.user_id == user_id,
            AppRefreshToken.revoked_at.is_(None),
        )
    )).all()
    now = datetime.utcnow()
    for row in rows:
        row.revoked_at = now
        session.add(row)
    if rows:
        await session.commit()
    return len(rows)
