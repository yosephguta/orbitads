from __future__ import annotations
from datetime import datetime
from typing import Optional

from sqlmodel import SQLModel, Field
from sqlalchemy import UniqueConstraint, Index
import sqlalchemy as sa


class PushDevice(SQLModel, table=True):
    """
    An Expo push token for one device (phase 1). One row per `expo_push_token`
    (unique). A token is upserted on `POST /devices/push-token` and reassigned to the
    current user if it previously belonged to someone else (shared phone / new login).

    `disabled_at` is set when the Expo push service reports the token is dead
    (DeviceNotRegistered, from a ticket or receipt), so `send_push` stops using it.
    Cleared implicitly: a fresh upsert re-enables the token (disabled_at → NULL).

    All datetimes are naive UTC (bug #24). `created_at` carries a server_default.
    """
    __tablename__ = 'push_devices'
    __table_args__ = (
        UniqueConstraint('expo_push_token', name='uq_push_devices_expo_push_token'),
        Index('ix_push_devices_user_id', 'user_id'),
    )

    id:              Optional[int] = Field(default=None, primary_key=True)
    user_id:         int           = Field(foreign_key='users.id')
    expo_push_token: str           = Field(max_length=255)
    platform:        str           = Field(max_length=10)   # 'ios' | 'android'
    app_version:     Optional[str] = Field(default=None, max_length=20)

    created_at:      datetime = Field(
        default_factory=datetime.utcnow,
        sa_column_kwargs={'server_default': sa.text('now()')},
    )
    last_seen_at:    Optional[datetime] = Field(default=None)
    disabled_at:     Optional[datetime] = Field(default=None)
