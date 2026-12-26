from __future__ import annotations
from datetime import datetime
from typing import Optional

from sqlmodel import SQLModel, Field
from sqlalchemy import UniqueConstraint, Index
import sqlalchemy as sa


class PushReceipt(SQLModel, table=True):
    """
    A pending Expo push receipt (app phase 3). `send_push` records one row per "ok"
    ticket it got back from the Expo send API; the receipts-recheck cron
    (`app/services/push_receipts.py`) re-polls Expo's getReceipts for rows that are
    still unresolved and disables any token Expo reports as `DeviceNotRegistered`.

    Expo keeps receipts for ~24 h, so a row is only useful inside that window; the
    cron deletes rows once checked or aged out. `expo_push_token` is kept (not a FK to
    push_devices, since a device may have been reassigned by then) so the recheck can
    disable the right token by value, reusing `_disable_token`.

    All datetimes are naive UTC (bug #24). `created_at` carries a server_default.
    """
    __tablename__ = 'push_receipts'
    __table_args__ = (
        UniqueConstraint('ticket_id', name='uq_push_receipts_ticket_id'),
        Index('ix_push_receipts_checked_at', 'checked_at'),
    )

    id:              Optional[int] = Field(default=None, primary_key=True)
    ticket_id:       str           = Field(max_length=255)
    expo_push_token: str           = Field(max_length=255)

    created_at:      datetime = Field(
        default_factory=datetime.utcnow,
        sa_column_kwargs={'server_default': sa.text('now()')},
    )
    checked_at:      Optional[datetime] = Field(default=None)
