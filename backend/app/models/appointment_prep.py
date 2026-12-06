from __future__ import annotations

"""
Appointment prep (step 4) — base Dealership plan feature.

A rep enters a customer first name, 1–3 inventory cars, and free-text notes
(trade-in, budget, who's coming, concerns); Claude Sonnet returns a one-screen
briefing (talking points, likely objections, discovery questions, alternatives).
"Practice this appointment" starts a practice session seeded from the prep.

`notes` can contain customer details, so notes + briefing_json are PURGED after 90
days (scripts/purge_practice_data.py) — the row and its counts stay.

All datetimes naive UTC (bug #24); cost_usd NUMERIC(10,4) via explicit sa.Column.
"""

from datetime import datetime
from decimal import Decimal
from typing import Optional

import sqlalchemy as sa
from sqlalchemy import Index
from sqlmodel import Field, SQLModel


class AppointmentPrep(SQLModel, table=True):
    __tablename__ = "appointment_preps"
    __table_args__ = (
        Index("ix_appointment_preps_dealership_created", "dealership_id", "created_at"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id")
    dealership_id: int = Field(foreign_key="dealerships.id")
    customer_name: str = Field(max_length=100)
    inventory_ids_json: Optional[str] = Field(default=None)  # TEXT — JSON array of inventory ids
    notes: Optional[str] = Field(default=None)               # TEXT — purged after 90d
    briefing_json: Optional[str] = Field(default=None)       # TEXT — purged after 90d
    language: str = Field(default="en", max_length=2)

    cost_usd: Decimal = Field(
        default=Decimal("0"),
        sa_column=sa.Column(sa.Numeric(10, 4), nullable=False, server_default=sa.text("0")),
    )

    created_at: datetime = Field(
        default_factory=datetime.utcnow,
        sa_column_kwargs={"server_default": sa.text("now()")},
    )
