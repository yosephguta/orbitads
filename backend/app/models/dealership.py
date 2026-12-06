from __future__ import annotations
from datetime import datetime, timezone
from typing import Optional
from sqlmodel import SQLModel, Field


class Dealership(SQLModel, table=True):
    __tablename__ = 'dealerships'

    id:               Optional[int] = Field(default=None, primary_key=True)
    dealer_group:     str           = Field(max_length=200)
    dealership_name:  str           = Field(max_length=200)
    location:         Optional[str] = Field(default=None, max_length=200)
    manager_user_id:  Optional[int] = Field(default=None)  # references users.id — no FK to avoid circular dep
    invite_code:      Optional[str] = Field(default=None, max_length=20, unique=True)
    required_tagline: Optional[str] = Field(default=None, max_length=200)
    required_tagline_es: Optional[str] = Field(default=None, max_length=200)
    platform_id:      Optional[int] = Field(default=None, foreign_key='dealer_platforms.id')
    website_url:      Optional[str] = Field(default=None, max_length=500)
    # ── Practice add-on (step 4) — a separate Stripe subscription on the manager's
    # customer (Option A). Reps inherit it on read (resolve_practice_access). These
    # fields are set ONLY by the add-on webhook handlers; the user's plan fields are
    # never touched for add-on events.
    practice_addon_status:             Optional[str]      = Field(default=None, max_length=20)   # active | cancelled | past_due | None
    practice_addon_subscription_id:    Optional[str]      = Field(default=None, max_length=255)
    practice_addon_current_period_end: Optional[datetime] = Field(default=None)  # paid-through; access stays until this passes after cancel
    created_at:       datetime      = Field(
        default_factory=datetime.utcnow
    )
