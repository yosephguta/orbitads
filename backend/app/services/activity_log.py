from __future__ import annotations

"""
Dealership activity logging (step 4) — product-usage events, written SERVER-SIDE
inside the existing endpoints (we don't trust the client for the real signals).

`log_activity(...)` is best-effort: it opens its OWN DB session and NEVER raises,
so a logging hiccup can't break the request it measures (same discipline as
record_api_usage). It writes one `dealership_activity_events` row.

Collapse: high-frequency events (inventory search as the rep types) pass
`collapse_seconds=N` — if the same user logged the same event_type within the last
N seconds, we UPDATE that row (meta + timestamp) instead of inserting a new one,
so a search box doesn't produce one row per keystroke.

The catalog of every event_type + meaning + retention lives in
`docs/metrics-catalog.md`.
"""

import json
from datetime import datetime, timedelta
from typing import Optional

from sqlmodel import select

from app.models.dealership_activity import DealershipActivityEvent

# Client-only events (POST /dealership/activity) are restricted to this allow-list
# — clicks we can't observe server-side. Anything else → 422.
ALLOWED_CLIENT_EVENTS = {
    "alternative_clicked",
    "listing_link_clicked",
    "carfax_clicked",
    "sticker_clicked",
    "copy_talking_points",
}


def _meta_to_json(meta: Optional[dict]) -> Optional[str]:
    if not meta:
        return None
    try:
        # Keep it small — guard against accidentally huge blobs.
        return json.dumps(meta)[:2000]
    except (TypeError, ValueError):
        return None


async def log_activity(
    user,
    event_type: str,
    *,
    inventory_id: Optional[int] = None,
    ref_id: Optional[int] = None,
    meta: Optional[dict] = None,
    collapse_seconds: Optional[int] = None,
) -> None:
    """Record one activity event for `user`'s dealership. Never raises."""
    try:
        if user is None or getattr(user, "dealership_id", None) is None:
            return
        from app.core.database import AsyncSessionLocal

        now = datetime.utcnow()
        meta_json = _meta_to_json(meta)

        async with AsyncSessionLocal() as session:
            if collapse_seconds:
                cutoff = now - timedelta(seconds=collapse_seconds)
                last = (await session.exec(
                    select(DealershipActivityEvent)
                    .where(
                        DealershipActivityEvent.user_id == user.id,
                        DealershipActivityEvent.event_type == event_type,
                        DealershipActivityEvent.created_at >= cutoff,
                    )
                    .order_by(DealershipActivityEvent.created_at.desc())
                    .limit(1)
                )).first()
                if last is not None:
                    last.meta_json = meta_json
                    last.inventory_id = inventory_id
                    last.ref_id = ref_id
                    last.created_at = now
                    session.add(last)
                    await session.commit()
                    return

            session.add(DealershipActivityEvent(
                user_id=user.id,
                dealership_id=user.dealership_id,
                event_type=event_type,
                inventory_id=inventory_id,
                ref_id=ref_id,
                meta_json=meta_json,
                created_at=now,
            ))
            await session.commit()
    except Exception as e:  # noqa: BLE001
        print(f"[activity] failed to log {event_type}: {e}")
