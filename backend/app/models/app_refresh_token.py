from __future__ import annotations
from datetime import datetime
from typing import Optional

from sqlmodel import SQLModel, Field
from sqlalchemy import UniqueConstraint, Index
import sqlalchemy as sa


class AppRefreshToken(SQLModel, table=True):
    """
    A long-lived refresh token for the mobile app (phase 1). The extension does
    NOT use these — it keeps its stateless 24h access token.

    Security:
      - Only the sha256 of the raw token is stored (`token_hash`), never the token
        itself. The raw token (secrets.token_urlsafe(32)) is returned to the app once,
        at issue time, and lives only in the device's secure storage.
      - Sliding 60-day lifetime: every refresh issues a NEW token (rotation), marks
        the old one `replaced_by_id`, and extends `expires_at`.
      - Reuse detection: presenting an already-replaced (or revoked) token revokes the
        whole chain and returns 401 (handled in the route).

    All datetimes are naive UTC (bug #24). `created_at` carries a server_default so a
    raw INSERT gets a value; `expires_at` is set explicitly in the route.
    """
    __tablename__ = 'app_refresh_tokens'
    __table_args__ = (
        UniqueConstraint('token_hash', name='uq_app_refresh_tokens_token_hash'),
        Index('ix_app_refresh_tokens_user_id', 'user_id'),
    )

    id:             Optional[int] = Field(default=None, primary_key=True)
    user_id:        int           = Field(foreign_key='users.id')
    token_hash:     str           = Field(max_length=64)   # sha256 hex digest
    device_label:   Optional[str] = Field(default=None, max_length=100)

    created_at:     datetime = Field(
        default_factory=datetime.utcnow,
        sa_column_kwargs={'server_default': sa.text('now()')},
    )
    last_used_at:   Optional[datetime] = Field(default=None)
    expires_at:     datetime
    revoked_at:     Optional[datetime] = Field(default=None)
    # The id of the token that replaced this one on rotation. Non-null means this
    # token has been used — presenting it again is a reuse attack → revoke the chain.
    replaced_by_id: Optional[int] = Field(default=None, foreign_key='app_refresh_tokens.id')
