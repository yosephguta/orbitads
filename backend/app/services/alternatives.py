from __future__ import annotations

"""
Alternative-vehicle search — "what else on our lot is close to this car?"

Same-body-class vehicles within ±10% price and ±2 model years, scored by
closeness (price, year, mileage). Shared by GET /dealership/inventory/{id}/
alternatives and by appointment prep so both use ONE implementation.

Scoped by the caller: pass the already-loaded source row; the search is pinned to
that row's dealership_id and excludes the row itself.
"""

from typing import List, Optional

from sqlmodel import select

from app.models.dealership_inventory import (
    DealershipInventory,
    DealershipInventoryRead,
)


async def find_alternatives(session, row, limit: int = 5) -> List[dict]:
    """Return up to `limit` closest alternative vehicles (as Read dicts with diffs).

    Empty list when there's no body_class or no price to anchor on.
    """
    limit = min(max(limit, 1), 10)
    if not row.body_class or row.price is None:
        return []

    filters = [
        DealershipInventory.dealership_id == row.dealership_id,
        DealershipInventory.status == "active",
        DealershipInventory.id != row.id,
        DealershipInventory.body_class == row.body_class,
        DealershipInventory.price.is_not(None),
        DealershipInventory.price >= row.price * 0.9,
        DealershipInventory.price <= row.price * 1.1,
    ]
    if row.year is not None:
        filters.append(DealershipInventory.year >= row.year - 2)
        filters.append(DealershipInventory.year <= row.year + 2)

    candidates = (await session.exec(
        select(DealershipInventory).where(*filters)
    )).all()

    scored = []
    for c in candidates:
        price_diff = (c.price - row.price) if c.price is not None else None
        year_diff = (c.year - row.year) if (c.year is not None and row.year is not None) else None
        mileage_diff = (
            (c.mileage - row.mileage)
            if (c.mileage is not None and row.mileage is not None) else None
        )
        # Closeness score — lower is closer. NULL mileage = neutral (0).
        score = abs(price_diff) / row.price if price_diff is not None else 0.0
        if year_diff is not None:
            score += abs(year_diff) / 5.0
        if mileage_diff is not None:
            score += abs(mileage_diff) / 50000.0
        item = DealershipInventoryRead.model_validate(c).model_dump()
        item["price_diff"] = price_diff
        item["year_diff"] = year_diff
        item["mileage_diff"] = mileage_diff
        scored.append((score, item))

    scored.sort(key=lambda t: t[0])
    return [it for _, it in scored[:limit]]
