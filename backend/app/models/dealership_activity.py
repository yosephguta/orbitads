from __future__ import annotations

"""
Dealership activity events (step 4) — product-usage tracking, written SERVER-SIDE
inside the existing endpoints where possible (don't trust the client).

One generic row per tracked action (inventory search, car detail open, highlights
viewed, alternatives requested, specs captured, prep created, practice
started/counted/completed, share created, plus allow-listed client-only clicks).
`docs/metrics-catalog.md` is the catalog of every event_type and its meaning.

`meta_json` holds a small JSON blob of extra context (e.g. result_count, scores,
cached flag). `ref_id` points at the related row (session id, prep id, …) when
there is one. All datetimes naive UTC (bug #24).
"""

from datetime import datetime
from typing import Optional

import sqlalchemy as sa
from sqlalchemy import Index
from sqlmodel import Field, SQLModel


class DealershipActivityEvent(SQLModel, table=True):
    __tablename__ = "dealership_activity_events"
    __table_args__ = (
        Index("ix_dealership_activity_dealership_created", "dealership_id", "created_at"),
        Index("ix_dealership_activity_user_created", "user_id", "created_at"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id")
    dealership_id: int = Field(foreign_key="dealerships.id")
    event_type: str = Field(max_length=40)
    inventory_id: Optional[int] = Field(default=None)  # no FK — events may outlive the row
    ref_id: Optional[int] = Field(default=None)        # session / prep id, etc.
    meta_json: Optional[str] = Field(default=None)     # TEXT — small
    created_at: datetime = Field(
        default_factory=datetime.utcnow,
        sa_column_kwargs={"server_default": sa.text("now()")},
    )
