from __future__ import annotations
from datetime import datetime
from typing import Optional
from sqlmodel import SQLModel, Field, Column, Text
from sqlalchemy import Index
import sqlalchemy as sa


class InventoryImport(SQLModel, table=True):
    """
    One inventory import run (phase 2). Every source — a page sync, a full scan, a
    CSV upload, or a feed — opens an InventoryImport, streams batches of vehicles
    into it, then finishes. A COMPLETE full_scan/csv run computes the missing list
    (cars not seen this run) and, after a manager/admin confirms, marks them sold.

    status lifecycle:
      in_progress            open, receiving batches
      applied                finished, add/update only (incomplete run, or page_sync,
                             or complete with no missing cars) — nothing to confirm
      awaiting_confirmation  complete run with missing cars → waiting on confirm-sold
      sold_confirmed         manager/admin said yes → missing cars marked sold
      sold_declined          manager/admin said no → add/update only
      blocked_sanity         complete run found < 70% of active cars → never offered sold
      abandoned              closing tab / error / stopped — incomplete, add/update only

    All datetimes naive UTC (bug #24). Counts are plain ints with server_default 0.
    """
    __tablename__ = 'inventory_imports'
    __table_args__ = (
        Index('ix_inventory_imports_dealership_started',
              'dealership_id', 'started_at'),
    )

    id:            Optional[int] = Field(default=None, primary_key=True)
    # The composite (dealership_id, started_at) index serves dealership lookups.
    dealership_id: int           = Field(foreign_key='dealerships.id')
    source:        str           = Field(max_length=20)  # page_sync|full_scan|csv|feed
    started_by:    Optional[int] = Field(default=None, foreign_key='users.id')

    started_at:    datetime = Field(
        default_factory=datetime.utcnow,
        sa_column_kwargs={'server_default': sa.text('now()')},
    )
    finished_at:   Optional[datetime] = Field(default=None)

    complete:      bool = Field(
        default=False,
        sa_column_kwargs={'server_default': sa.text('false')},
    )

    # Counts
    received:      int = Field(default=0, sa_column_kwargs={'server_default': sa.text('0')})
    created:       int = Field(default=0, sa_column_kwargs={'server_default': sa.text('0')})
    updated:       int = Field(default=0, sa_column_kwargs={'server_default': sa.text('0')})
    reactivated:   int = Field(default=0, sa_column_kwargs={'server_default': sa.text('0')})
    skipped:       int = Field(default=0, sa_column_kwargs={'server_default': sa.text('0')})
    missing:       int = Field(default=0, sa_column_kwargs={'server_default': sa.text('0')})

    missing_ids_json: Optional[str] = Field(default=None, sa_column=Column(Text))

    status:        str = Field(
        default='in_progress', max_length=25,
        sa_column_kwargs={'server_default': 'in_progress'},
    )
    confirmed_by:  Optional[int] = Field(default=None, foreign_key='users.id')
    confirmed_at:  Optional[datetime] = Field(default=None)
