"""
Effective video theme for the mobile app (app phase 3).

The app's main send path uses the rep's saved defaults — no theme picker. The theme
comes from, in order:
  1. the rep's explicit `users.default_video_theme` (set via Account → "Change style"),
     if it's one of the standard themes;
  2. else the theme the rep uses most in practice — their most-common `ad_events.theme_used`
     (standard themes only, ignoring custom-script jobs);
  3. else the first standard theme ('family').

`/auth/me` returns the result as `effective_video_theme`, so the app never guesses and
never offers the Custom theme (not supported in the app this phase).

NOTE (Python 3.9): Optional[...] from typing — never `X | None` (#46).
"""
from typing import Optional

import sqlalchemy as sa
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.ad_event import AdEvent
from app.services.script_generator import THEME_GUIDANCE

# The 7 themes the app may use (the extension's video theme list). 'custom' is NOT
# here — custom-script jobs are excluded and the app never offers a custom theme.
STANDARD_THEMES = list(THEME_GUIDANCE.keys())
DEFAULT_THEME = STANDARD_THEMES[0]  # 'family'


async def most_used_theme(session: AsyncSession, user_id: int) -> Optional[str]:
    """The rep's most-common standard `ad_events.theme_used`, or None if they have none."""
    rows = (
        await session.exec(
            select(AdEvent.theme_used, sa.func.count().label("n"))
            .where(AdEvent.user_id == user_id, AdEvent.theme_used.is_not(None))
            .group_by(AdEvent.theme_used)
            .order_by(sa.func.count().desc())
        )
    ).all()
    for theme, _n in rows:
        if theme in STANDARD_THEMES:
            return theme
    return None


async def resolve_effective_theme(session: AsyncSession, user) -> str:
    """The theme the app should use for this rep's videos (always a standard theme)."""
    chosen = user.default_video_theme
    if chosen and chosen in STANDARD_THEMES:
        return chosen
    used = await most_used_theme(session, user.id)
    if used:
        return used
    return DEFAULT_THEME
