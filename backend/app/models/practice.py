from __future__ import annotations

"""
Sales-practice models (step 4).

`practice_sessions` = one role-play session: a rep practices a scenario against an
AI customer (Claude Haiku) using a real inventory car, then gets scored (Sonnet).
`practice_turns` = the transcript, one row per message. Transcripts are PURGED
after 30 days (scripts/purge_practice_data.py) — the session row (scores/summary)
stays forever.

All datetimes are naive UTC (bug #24): default_factory=datetime.utcnow on the
Python side; created_at/started_at also carry a server_default so a raw INSERT gets
a value. `cost_usd` is NUMERIC(10,4) via an explicit sa.Column so create_all and the
migration produce the same precision.
"""

from datetime import datetime
from decimal import Decimal
from typing import Optional

import sqlalchemy as sa
from sqlalchemy import Index
from sqlmodel import Field, SQLModel


class PracticeSession(SQLModel, table=True):
    __tablename__ = "practice_sessions"
    __table_args__ = (
        Index("ix_practice_sessions_user_started", "user_id", "started_at"),
        Index("ix_practice_sessions_dealership_started", "dealership_id", "started_at"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id")
    dealership_id: int = Field(foreign_key="dealerships.id")
    inventory_id: Optional[int] = Field(default=None, foreign_key="dealership_inventory.id")
    prep_id: Optional[int] = Field(default=None, foreign_key="appointment_preps.id")

    scenario: str = Field(max_length=30)
    difficulty: str = Field(max_length=10)
    language: str = Field(max_length=2)
    status: str = Field(default="active", max_length=10)  # active | completed | abandoned

    # counted = the rep has sent their first message (misclicks don't count).
    counted: bool = Field(default=False)
    rep_turns: int = Field(default=0)

    started_at: datetime = Field(
        default_factory=datetime.utcnow,
        sa_column_kwargs={"server_default": sa.text("now()")},
    )
    first_message_at: Optional[datetime] = Field(default=None)
    ended_at: Optional[datetime] = Field(default=None)

    # Scoring output (set at /end). null skills are allowed inside scores_json
    # (a skill the scenario didn't exercise). summary is manager-safe (no quotes).
    scores_json: Optional[str] = Field(default=None)  # TEXT
    summary: Optional[str] = Field(default=None)       # TEXT
    tips_json: Optional[str] = Field(default=None)     # TEXT

    cost_usd: Decimal = Field(
        default=Decimal("0"),
        sa_column=sa.Column(sa.Numeric(10, 4), nullable=False, server_default=sa.text("0")),
    )
    voice_chars: int = Field(default=0)

    created_at: datetime = Field(
        default_factory=datetime.utcnow,
        sa_column_kwargs={"server_default": sa.text("now()")},
    )


class PracticeTurn(SQLModel, table=True):
    """One message in a session. PURGED after 30 days (transcript retention)."""
    __tablename__ = "practice_turns"
    __table_args__ = (
        Index("ix_practice_turns_session_idx", "session_id", "idx"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    session_id: int = Field(foreign_key="practice_sessions.id")
    idx: int
    role: str = Field(max_length=10)  # rep | customer
    text: Optional[str] = Field(default=None)  # TEXT
    input_mode: Optional[str] = Field(default=None, max_length=10)  # typed | voice | null
    created_at: datetime = Field(
        default_factory=datetime.utcnow,
        sa_column_kwargs={"server_default": sa.text("now()")},
    )
