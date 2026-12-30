from __future__ import annotations
from datetime import datetime
from typing import Optional

from sqlmodel import SQLModel, Field
from sqlalchemy import UniqueConstraint, Index
import sqlalchemy as sa


class VideoShare(SQLModel, table=True):
    """
    A per-customer share link for a completed video job (step 3, "Send video").

    The rep creates one link per customer; they text it from their own phone.
    `token` is from secrets.token_urlsafe(16) (~22 url-safe chars, fits VARCHAR(32)),
    unguessable. Links expire 14 days after creation (`expires_at`); the rep can
    also revoke early (`revoked_at`). `last_event_at` is bumped on every view event.

    All datetimes are naive UTC (bug #24): default_factory=datetime.utcnow on the
    Python side; created_at also has a server_default so a raw INSERT gets a value.
    `expires_at` is set explicitly in the route (created + 14 days) — no server default.
    """
    __tablename__ = 'video_shares'
    __table_args__ = (
        UniqueConstraint('token', name='uq_video_shares_token'),
        Index('ix_video_shares_user_created', 'user_id', 'created_at'),
        Index('ix_video_shares_job_id', 'job_id'),
    )

    id:            Optional[int] = Field(default=None, primary_key=True)
    token:         str           = Field(max_length=32)
    job_id:        int           = Field(foreign_key='jobs.id')
    user_id:       int           = Field(foreign_key='users.id')
    customer_name: str           = Field(max_length=100)

    created_at:    datetime = Field(
        default_factory=datetime.utcnow,
        sa_column_kwargs={'server_default': sa.text('now()')},
    )
    expires_at:    datetime
    revoked_at:    Optional[datetime] = Field(default=None)
    last_event_at: Optional[datetime] = Field(default=None)


class VideoShareEvent(SQLModel, table=True):
    """
    One view event on a share link: 'opened' (page loaded) or 'watched' (video
    played past 3s). `viewer_id` is a random id the share page keeps in the
    viewer's localStorage (in-memory fallback) so repeat visits are distinguishable
    and reloads can be deduped. `ip_hash` is sha256(ip + SECRET_KEY) — the raw IP is
    never stored. All naive UTC (bug #24).
    """
    __tablename__ = 'video_share_events'
    __table_args__ = (
        Index('ix_video_share_events_share_created', 'share_id', 'created_at'),
    )

    id:         Optional[int] = Field(default=None, primary_key=True)
    share_id:   int           = Field(foreign_key='video_shares.id')
    event_type: str           = Field(max_length=10)   # 'opened' | 'watched'
    viewer_id:  str           = Field(max_length=40)
    created_at: datetime = Field(
        default_factory=datetime.utcnow,
        sa_column_kwargs={'server_default': sa.text('now()')},
    )
    user_agent: Optional[str] = Field(default=None, max_length=200)
    ip_hash:    Optional[str] = Field(default=None, max_length=64)


class PendingOpenedPush(SQLModel, table=True):
    """
    A held "opened" push for a share view (item 3, 2026-12-29).

    When a customer OPENS a share link but hasn't watched yet, we do NOT push
    immediately — we insert a row here with due_at = created + 90s and let the
    1-minute cron (app/services/share_push_cron.py) send it, and only if that
    viewer still hasn't watched by then. A `watched` event pushes at once and marks
    any matching pending row resolved, so the rep gets exactly ONE alert per view.
    The hold is a DB row (not an in-process sleep), so it survives a backend restart.

    `resolution`: 'sent' (opened push went out), 'watched' (superseded — the viewer
    watched, so no opened push), or 'gone' (share/user vanished). All naive UTC (#24).
    """
    __tablename__ = 'pending_opened_pushes'
    __table_args__ = (
        UniqueConstraint('event_id', name='uq_pending_opened_pushes_event'),
        Index('ix_pending_opened_pushes_due', 'due_at', 'resolved_at'),
    )

    id:          Optional[int] = Field(default=None, primary_key=True)
    share_id:    int           = Field(foreign_key='video_shares.id')
    event_id:    int           = Field(foreign_key='video_share_events.id')
    user_id:     int           = Field(foreign_key='users.id')
    viewer_id:   str           = Field(max_length=40)
    due_at:      datetime
    created_at:  datetime = Field(
        default_factory=datetime.utcnow,
        sa_column_kwargs={'server_default': sa.text('now()')},
    )
    resolved_at: Optional[datetime] = Field(default=None)
    resolution:  Optional[str] = Field(default=None, max_length=10)


# ── API read shapes ───────────────────────────────────────────
class ShareCreate(SQLModel):
    job_id: int
    customer_name: str


class ShareCreateResponse(SQLModel):
    id: int
    token: str
    url: str
    customer_name: str
    expires_at: datetime
    # Additive (app phase 3): the car title, so the app's share sheet can prefill
    # "Hi {name}, here's a video of the {vehicle_title} …". Old clients ignore it.
    vehicle_title: Optional[str] = None


class ShareRead(SQLModel):
    """One row in GET /shares?job_id= — includes derived status + counts."""
    id: int
    customer_name: str
    url: str
    created_at: datetime
    expires_at: datetime
    expired: bool
    status: str            # 'not_opened' | 'opened' | 'watched'
    watch_count: int
    open_count: int
    last_event_at: Optional[datetime]
