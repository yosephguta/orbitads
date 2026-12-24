from __future__ import annotations
from datetime import datetime, timezone
from typing import Optional
from sqlmodel import SQLModel, Field
import sqlalchemy as sa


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
    # ── Inventory (phase 2) ────────────────────────────────────────────────────
    # inventory_updated_at: set by each COMPLETE import (full scan / CSV / feed).
    inventory_updated_at: Optional[datetime] = Field(default=None)
    # window_sticker_url_template: a URL with a {vin} placeholder; the backend
    #   returns the filled-in window_sticker_url on each applicable car. Admin sets
    #   it. window_sticker_condition ∈ 'new' | 'used' | 'all' — which cars it
    #   applies to (JBA: new only). The backend never fetches the sticker (Akamai
    #   blocks server-side fetches) — the client opens the link.
    window_sticker_url_template: Optional[str] = Field(default=None, max_length=500)
    window_sticker_condition:    Optional[str] = Field(default=None, max_length=10)
    # pricing_approved: a real boolean (not derived) so inventory reads don't need a
    #   join/aggregate and the "pricing not approved yet" banner is cheap. Flipped
    #   true by PUT price-labels once an advertised label is approved; until then the
    #   import keeps today's price behavior (the submitted card price).
    pricing_approved: bool = Field(
        default=False,
        sa_column_kwargs={'server_default': sa.text('false')},
    )
    created_at:       datetime      = Field(
        default_factory=datetime.utcnow
    )
