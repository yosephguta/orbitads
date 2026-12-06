"""
Appointment-prep endpoints (step 4) — base Dealership-plan feature (no add-on).

prefix: /appointment-preps  (mounted under /api/v1)
  POST /appointment-preps        create a briefing for an upcoming appointment
  GET  /appointment-preps        the rep's recent preps (newest first)
  GET  /appointment-preps/{id}   one prep + briefing (owner only — notes hold PII)

Behind require_dealership_member, scoped to the caller. Notes/briefing hold
customer details, so they're purged after 90 days (scripts/purge_practice_data.py);
the row + its counts stay. Naive UTC (bug #24).
"""
import json
from datetime import datetime
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.database import get_session
from app.core.dealership_access import require_dealership_member
from app.models.appointment_prep import AppointmentPrep
from app.models.dealership_inventory import DealershipInventory
from app.services import appointment_prep as prep_svc
from app.services.activity_log import log_activity

router = APIRouter(prefix="/appointment-preps", tags=["appointment-preps"])

MAX_CARS = 3
MAX_NOTES = 4000


class PrepCreate(BaseModel):
    customer_name: str
    inventory_ids: List[int]
    notes: Optional[str] = None


def _prep_read(prep: AppointmentPrep) -> dict:
    briefing = None
    if prep.briefing_json:
        try:
            briefing = json.loads(prep.briefing_json)
        except (ValueError, TypeError):
            briefing = None
    inventory_ids = []
    if prep.inventory_ids_json:
        try:
            inventory_ids = json.loads(prep.inventory_ids_json)
        except (ValueError, TypeError):
            inventory_ids = []
    return {
        "id": prep.id,
        "customer_name": prep.customer_name,
        "inventory_ids": inventory_ids,
        "notes": prep.notes,
        "briefing": briefing,
        "language": prep.language,
        "created_at": prep.created_at,
        "purged": bool(prep.briefing_json is None and prep.notes is None),
    }


# ── POST / ─────────────────────────────────────────────────────
@router.post("")
async def create_prep(
    payload: PrepCreate,
    current_user=Depends(require_dealership_member),
    session: Annotated[AsyncSession, Depends(get_session)] = None,
):
    name = (payload.customer_name or "").strip()
    if not (1 <= len(name) <= 100):
        raise HTTPException(422, detail="customer_name must be 1-100 characters.")
    ids = list(dict.fromkeys(payload.inventory_ids or []))  # dedup, preserve order
    if not (1 <= len(ids) <= MAX_CARS):
        raise HTTPException(422, detail=f"Pick 1-{MAX_CARS} cars.")

    rows = []
    for iid in ids:
        row = await session.get(DealershipInventory, iid)
        if not row or row.dealership_id != current_user.dealership_id:
            raise HTTPException(404, detail=f"Inventory item {iid} not found.")
        rows.append(row)

    notes = (payload.notes or "").strip()[:MAX_NOTES]
    language = current_user.highlights_language if current_user.highlights_language in ("en", "es") else "en"

    try:
        briefing, cost = await prep_svc.generate_briefing(
            session, name, notes, rows, language, current_user.id
        )
    except prep_svc.PrepUnavailable:
        raise HTTPException(502, detail={"code": "PREP_UNAVAILABLE"})

    now = datetime.utcnow()
    prep = AppointmentPrep(
        user_id=current_user.id,
        dealership_id=current_user.dealership_id,
        customer_name=name,
        inventory_ids_json=json.dumps(ids),
        notes=notes or None,
        briefing_json=json.dumps(briefing),
        language=language,
        cost_usd=cost,
        created_at=now,
    )
    session.add(prep)
    await session.commit()
    await session.refresh(prep)

    await log_activity(
        current_user, "prep_created", ref_id=prep.id,
        meta={"car_count": len(ids), "language": language},
    )
    return _prep_read(prep)


# ── GET / (list) ───────────────────────────────────────────────
@router.get("")
async def list_preps(
    current_user=Depends(require_dealership_member),
    session: Annotated[AsyncSession, Depends(get_session)] = None,
    limit: int = Query(default=20),
):
    limit = min(max(limit, 1), 100)
    rows = (await session.exec(
        select(AppointmentPrep)
        .where(AppointmentPrep.user_id == current_user.id)
        .order_by(AppointmentPrep.created_at.desc())
        .limit(limit)
    )).all()
    # List view omits the full briefing/notes (lighter payload); detail has them.
    return {"items": [{
        "id": p.id,
        "customer_name": p.customer_name,
        "language": p.language,
        "created_at": p.created_at,
        "purged": bool(p.briefing_json is None and p.notes is None),
    } for p in rows]}


# ── GET /{id} ──────────────────────────────────────────────────
@router.get("/{prep_id}")
async def get_prep(
    prep_id: int,
    current_user=Depends(require_dealership_member),
    session: Annotated[AsyncSession, Depends(get_session)] = None,
):
    prep = await session.get(AppointmentPrep, prep_id)
    if not prep or prep.user_id != current_user.id:
        raise HTTPException(404, detail="Appointment prep not found.")
    return _prep_read(prep)
