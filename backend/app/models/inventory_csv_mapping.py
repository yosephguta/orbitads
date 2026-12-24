from __future__ import annotations
from datetime import datetime
from typing import Optional
from sqlmodel import SQLModel, Field, Column, Text
from sqlalchemy import UniqueConstraint
import sqlalchemy as sa


class InventoryCsvMapping(SQLModel, table=True):
    """
    A dealership's saved CSV column mapping (phase 2). One row per dealership
    (UNIQUE(dealership_id)): maps the dealer's CSV headers → our vehicle fields and
    price lines, so later uploads reuse it in one step. `mapping_json` shape:
      {"fields": {"vin": "<header>", "stock_number": "<header>", ...},
       "photo_urls": "<header>", "price_lines": [{"header": "<header>",
       "label": "MSRP", "kind": "msrp"}, ...]}

    All datetimes naive UTC (bug #24).
    """
    __tablename__ = 'inventory_csv_mappings'
    __table_args__ = (
        UniqueConstraint('dealership_id', name='uq_inventory_csv_mappings_dealership'),
    )

    id:            Optional[int] = Field(default=None, primary_key=True)
    # The UNIQUE(dealership_id) index serves dealership lookups.
    dealership_id: int           = Field(foreign_key='dealerships.id')
    mapping_json:  Optional[str] = Field(default=None, sa_column=Column(Text))
    updated_by:    Optional[int] = Field(default=None, foreign_key='users.id')
    updated_at:    datetime = Field(
        default_factory=datetime.utcnow,
        sa_column_kwargs={'server_default': sa.text('now()')},
    )
