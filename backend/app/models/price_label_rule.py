from __future__ import annotations
from datetime import datetime
from typing import Optional
from sqlmodel import SQLModel, Field
from sqlalchemy import UniqueConstraint
import sqlalchemy as sa


class DealershipPriceLabelRule(SQLModel, table=True):
    """
    Per-dealership approval of a price label (phase 2). Every import maps each price
    line's label through these rules to decide its `kind` and whether it's the one
    advertised (final) line. Approval is done once per dealership by a manager or
    admin; a label never seen before is stored with kind='unknown' and the
    dealership is flagged for review — it's NEVER guessed.

    Keyed by (dealership_id, condition, normalized_label). `condition` is 'new' or
    'used' so each can have exactly one advertised line (enforced in the service,
    not a DB constraint — a partial-unique index is avoided for portability).

    - normalized_label: lowercased, whitespace-collapsed label (the match key).
    - display_label: the label exactly as first seen (for the UI).
    - kind: msrp|discount|rebate|fee|conditional|final|unknown.
    - is_advertised: this label is the dealer's advertised (customer-facing) price
      for this condition. The import copies that line's amount into `price`.
    - approved_by/approved_at: NULL until a manager/admin approves the rule.

    All datetimes naive UTC (bug #24).
    """
    __tablename__ = 'dealership_price_label_rules'
    __table_args__ = (
        # The unique index also serves dealership_id-prefix lookups.
        UniqueConstraint('dealership_id', 'condition', 'normalized_label',
                         name='uq_price_label_rule_dealership_condition_label'),
    )

    id:               Optional[int] = Field(default=None, primary_key=True)
    dealership_id:    int           = Field(foreign_key='dealerships.id')
    condition:        str           = Field(max_length=10)   # 'new' | 'used'
    normalized_label: str           = Field(max_length=120)
    display_label:    Optional[str] = Field(default=None, max_length=120)

    kind:         str  = Field(
        default='unknown', max_length=12,
        sa_column_kwargs={'server_default': 'unknown'},
    )
    is_advertised: bool = Field(
        default=False,
        sa_column_kwargs={'server_default': sa.text('false')},
    )

    approved_by: Optional[int]      = Field(default=None, foreign_key='users.id')
    approved_at: Optional[datetime] = Field(default=None)

    created_at:  datetime = Field(
        default_factory=datetime.utcnow,
        sa_column_kwargs={'server_default': sa.text('now()')},
    )
    updated_at:  datetime = Field(
        default_factory=datetime.utcnow,
        sa_column_kwargs={'server_default': sa.text('now()')},
    )
