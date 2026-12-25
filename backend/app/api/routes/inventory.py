"""
Dealership-owned inventory endpoints.

Prefix /dealership/inventory. Every route is gated by require_dealership_member
(active Dealership plan + a dealership_id) and scoped to current_user.dealership_id
— no route ever accepts a dealership_id from the request.

  POST /dealership/inventory/sync      upsert a page of vehicles (extension sync)
  GET  /dealership/inventory           list / search
  GET  /dealership/inventory/{id}      one vehicle (404 if not this dealership's)

No slowapi limits here (avoids bugs #70/#71). Naive UTC everywhere (bug #24).
"""
import json
import re
from datetime import datetime
from typing import List, Optional, Union
from urllib.parse import urlparse

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from pydantic import BaseModel
import sqlalchemy as sa
from sqlalchemy import and_, case, func, or_
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from sqlalchemy.exc import IntegrityError

from app.core.database import get_session
from app.core.dealership_access import require_dealership_member, require_inventory_manager
from app.models.dealership import Dealership
from app.models.dealership_inventory import (
    DealershipInventory,
    DealershipInventoryRead,
)
from app.models.inventory_highlights import InventoryHighlights
from app.models.inventory_import import InventoryImport
from app.services import highlights as highlights_svc
from app.services import inventory_import as imp
from app.services.activity_log import log_activity
from app.services.alternatives import find_alternatives
from app.services.body_style import normalize_body_style
from app.services.config_access import _bare_domain, get_config_access
from app.services.photo_classifier import (
    classify_photos_batch,
    lead_with_hero,
    sort_into_walkaround,
)
from app.services.vin_decoder import decode_vin

router = APIRouter(prefix="/dealership/inventory", tags=["dealership-inventory"])

MAX_VEHICLES_PER_SYNC = 50
VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")


# ── Request / response shapes ─────────────────────────────────
class InventoryVehicleIn(BaseModel):
    # Optional so a card with no detectable VIN doesn't 422 the whole batch — the
    # route skips it with reason "invalid VIN" (via _clean_vin) instead.
    vin: Optional[str] = None
    stock_number: Optional[str] = None
    condition: Optional[str] = None
    year: Optional[int] = None
    make: Optional[str] = None
    model: Optional[str] = None
    trim: Optional[str] = None
    # price / mileage may arrive as "$27,297" / "12,345 mi" or as plain ints
    price: Optional[Union[int, str]] = None
    mileage: Optional[Union[int, str]] = None
    exterior_color: Optional[str] = None
    interior_color: Optional[str] = None
    listing_url: Optional[str] = None
    photo_urls: Optional[List[str]] = None
    carfax_url: Optional[str] = None
    # Additive (phase 2): a page sync may now carry the card's price lines.
    price_lines: Optional[List[dict]] = None


class InventorySyncIn(BaseModel):
    source_page_url: str
    vehicles: List[InventoryVehicleIn]


# ── Parsing helpers ───────────────────────────────────────────
def _parse_int(val) -> Optional[int]:
    """Parse '$27,297' / '12,345 mi' / 27297 → int; unparseable → None."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val)
    s = str(val).strip()
    if not s:
        return None
    s = s.split(".")[0]  # whole units only; drop any decimal part
    digits = re.sub(r"[^\d]", "", s)
    if not digits:
        return None
    try:
        return int(digits)
    except ValueError:
        return None


def _clean_vin(v) -> Optional[str]:
    if not v:
        return None
    vv = str(v).strip().upper()
    return vv if VIN_RE.match(vv) else None


def _strip_url(u) -> Optional[str]:
    """Drop query string + fragment (bug #65)."""
    if not u:
        return None
    s = str(u).strip()
    if not s:
        return None
    s = s.split("#", 1)[0].split("?", 1)[0]
    return s or None


def _norm_condition(c) -> Optional[str]:
    if not c:
        return None
    cc = str(c).strip().lower()
    if cc in ("new", "used"):
        return cc
    if "new" in cc:
        return "new"
    if any(k in cc for k in ("used", "pre-owned", "preowned", "cpo", "certified")):
        return "used"
    return None


def _host_of(url) -> Optional[str]:
    """Bare host (no www.) of a URL."""
    if not url:
        return None
    host = urlparse(str(url)).hostname
    if host:
        return _bare_domain(host)
    # Fallback for bare 'domain.com/...' inputs without a scheme
    return _bare_domain(url)


# NHTSA background fill moved to app.services.inventory_import.nhtsa_fill_inventory
# (shared by /sync and every import source). decode_vin/normalize_body_style are
# still used by the service, not here.


# ── POST /sync ─────────────────────────────────────────────────
# Thin wrapper over the one import service (phase 2): a single page-sync batch,
# source='page_sync', never complete, never removes. Manager/admin only now
# (reps lost inventory write access in phase 2) — require_inventory_manager.
@router.post("/sync")
async def sync_inventory(
    payload: InventorySyncIn,
    background_tasks: BackgroundTasks,
    current_user=Depends(require_inventory_manager),
    session: AsyncSession = Depends(get_session),
):
    did = current_user.dealership_id
    dealership = await session.get(Dealership, did)
    if dealership is None:
        raise HTTPException(status_code=404, detail="Dealership not found.")

    if len(payload.vehicles) > MAX_VEHICLES_PER_SYNC:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Too many vehicles (max {MAX_VEHICLES_PER_SYNC}).",
        )

    # Allowed domains for this user's dealership config.
    ca = await get_config_access(current_user, session)
    allowed_bare = {
        _bare_domain(d) for d in ca["allowed_config_domains"] if _bare_domain(d)
    }

    # source_page_url domain must be allowed → else 403 for the whole request.
    page_host = _host_of(payload.source_page_url)
    if not page_host or page_host not in allowed_bare:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "DOMAIN_NOT_ALLOWED", "domain": page_host},
        )

    # Open a page_sync import, apply one batch, finish incomplete (add/update only).
    now = datetime.utcnow()
    rec = InventoryImport(
        dealership_id=did, source="page_sync", started_by=current_user.id,
        started_at=now, status="in_progress",
    )
    session.add(rec)
    await session.commit()
    await session.refresh(rec)

    vehicles = [v.model_dump() for v in payload.vehicles]
    res = await imp.apply_batch(
        session, dealership, vehicles, rec.id, current_user.id, "page_sync",
        allowed_bare=allowed_bare, host_of=_host_of,
    )
    rec.received += res["received"]
    rec.created += res["created"]
    rec.updated += res["updated"]
    rec.reactivated += res["reactivated"]
    rec.skipped += len(res["skipped"])
    session.add(rec)
    await session.commit()
    await imp.finish_import(session, rec, dealership, complete=False)

    if res["row_ids"]:
        background_tasks.add_task(imp.nhtsa_fill_inventory, res["row_ids"])

    # Backward-compatible shape (+ additive reactivated).
    return {
        "received": res["received"],
        "created": res["created"],
        "updated": res["updated"],
        "reactivated": res["reactivated"],
        "skipped": res["skipped"],
    }


# ── GET / (list / search) ──────────────────────────────────────
# status (phase 2): 'active' | 'sold' | 'all' | (omitted → default). The default
# shows active + cars sold within 60 days; an exact stock#/VIN match also surfaces
# older sold cars. Items carry status/sold_at/msrp/price_lines/window_sticker_url/
# carfax_url; the response includes inventory_updated_at. Reps may read (sold
# badge is a client concern). Search/visibility live in inventory_import.query_inventory.
@router.get("")
async def list_inventory(
    current_user=Depends(require_dealership_member),
    session: AsyncSession = Depends(get_session),
    q: Optional[str] = Query(default=None),
    condition: Optional[str] = Query(default=None),
    status_param: Optional[str] = Query(default=None, alias="status"),
    limit: int = Query(default=50),
    offset: int = Query(default=0),
):
    did = current_user.dealership_id
    dealership = await session.get(Dealership, did)

    rows, total = await imp.query_inventory(
        session, did, q, condition, status_param, limit, offset
    )
    items = [imp.item_dict(dealership, r) for r in rows]

    # Activity: a search (with a query) — collapse rapid keystrokes into one row
    # per 10s, storing the latest query + result count (not every keystroke).
    if q and q.strip():
        await log_activity(
            current_user, "inventory_search",
            meta={"q": q.strip()[:100], "result_count": int(total)},
            collapse_seconds=10,
        )
    return {
        "items": items, "total": total,
        "inventory_updated_at": dealership.inventory_updated_at.isoformat()
        if dealership and dealership.inventory_updated_at else None,
    }


# ── GET /{id} ──────────────────────────────────────────────────
@router.get("/{inventory_id}")
async def get_inventory_item(
    inventory_id: int,
    current_user=Depends(require_dealership_member),
    session: AsyncSession = Depends(get_session),
):
    row = await session.get(DealershipInventory, inventory_id)
    if not row or row.dealership_id != current_user.dealership_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Inventory item not found.",
        )
    dealership = await session.get(Dealership, current_user.dealership_id)
    await log_activity(current_user, "car_detail_open", inventory_id=row.id)
    return imp.item_dict(dealership, row)


# ── PUT /{id}/specs ────────────────────────────────────────────
# Detail-page (VDP) specs captured by the extension (session 2).
MAX_SPEC_ROWS = 100
MAX_HIGHLIGHTS = 60
MAX_PACKAGES = 30
MAX_PACKAGE_ITEMS = 60
STR_CAP = 200


class PackageIn(BaseModel):
    name: Optional[str] = None
    items: Optional[List[str]] = None


class SpecsIn(BaseModel):
    source_page_url: str
    spec_table: Optional[dict] = None          # {label: value}
    highlights: Optional[List[str]] = None
    packages: Optional[List[PackageIn]] = None
    window_sticker_url: Optional[str] = None
    carfax_url: Optional[str] = None
    stock_number: Optional[str] = None
    exterior_color: Optional[str] = None
    interior_color: Optional[str] = None
    price: Optional[Union[int, str]] = None
    mileage: Optional[Union[int, str]] = None


def _cap_str(v) -> Optional[str]:
    """Trim + cap a string at STR_CAP chars. None/empty → None."""
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    return s[:STR_CAP]


@router.put("/{inventory_id}/specs", response_model=DealershipInventoryRead)
async def put_specs(
    inventory_id: int,
    payload: SpecsIn,
    current_user=Depends(require_dealership_member),
    session: AsyncSession = Depends(get_session),
):
    row = await session.get(DealershipInventory, inventory_id)
    if not row or row.dealership_id != current_user.dealership_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Inventory item not found.",
        )

    # ── Size limits → 422 ──────────────────────────────────────
    spec_table = payload.spec_table or {}
    highlights = payload.highlights or []
    packages = payload.packages or []
    if len(spec_table) > MAX_SPEC_ROWS:
        raise HTTPException(422, detail=f"Too many spec rows (max {MAX_SPEC_ROWS}).")
    if len(highlights) > MAX_HIGHLIGHTS:
        raise HTTPException(422, detail=f"Too many highlights (max {MAX_HIGHLIGHTS}).")
    if len(packages) > MAX_PACKAGES:
        raise HTTPException(422, detail=f"Too many packages (max {MAX_PACKAGES}).")
    for p in packages:
        if p.items and len(p.items) > MAX_PACKAGE_ITEMS:
            raise HTTPException(
                422, detail=f"Too many items in a package (max {MAX_PACKAGE_ITEMS}).")

    # ── Domain checks → 403 ────────────────────────────────────
    ca = await get_config_access(current_user, session)
    allowed_bare = {
        _bare_domain(d) for d in ca["allowed_config_domains"] if _bare_domain(d)
    }
    page_host = _host_of(payload.source_page_url)
    if not page_host or page_host not in allowed_bare:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "DOMAIN_NOT_ALLOWED", "domain": page_host},
        )
    # source_page_url host must match the row's listing_url host.
    row_host = _host_of(row.listing_url)
    if not row_host or page_host != row_host:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "URL_MISMATCH", "page_host": page_host, "row_host": row_host},
        )

    # ── Build specs_json (trim + cap strings) ──────────────────
    clean_spec_table = {}
    for k, v in spec_table.items():
        ck = _cap_str(k)
        cv = _cap_str(v)
        if ck is not None and cv is not None:
            clean_spec_table[ck] = cv
    clean_highlights = [h for h in (_cap_str(x) for x in highlights) if h]
    clean_packages = []
    for p in packages:
        pname = _cap_str(p.name)
        pitems = [i for i in (_cap_str(x) for x in (p.items or [])) if i]
        if pname or pitems:
            clean_packages.append({"name": pname, "items": pitems})

    specs_obj = {
        "spec_table": clean_spec_table,
        "highlights": clean_highlights,
        "packages": clean_packages,
        "window_sticker_url": _cap_str(payload.window_sticker_url),
    }
    row.specs_json = json.dumps(specs_obj)
    row.specs_source = "detail_page"
    row.specs_captured_at = datetime.utcnow()

    # ── Merge non-null scalar fields (non-null wins, like sync) ─
    cx = _cap_str(payload.carfax_url)
    if cx is not None:
        row.carfax_url = _strip_url(cx)
    sn = _cap_str(payload.stock_number)
    if sn is not None:
        row.stock_number = sn
    ec = _cap_str(payload.exterior_color)
    if ec is not None:
        row.exterior_color = ec
    ic = _cap_str(payload.interior_color)
    if ic is not None:
        row.interior_color = ic
    pr = _parse_int(payload.price)
    if pr is not None:
        row.price = pr
    mi = _parse_int(payload.mileage)
    if mi is not None:
        row.mileage = mi

    row.updated_at = datetime.utcnow()
    session.add(row)
    await session.commit()
    await session.refresh(row)
    await log_activity(
        current_user, "specs_captured",
        inventory_id=row.id,
        meta={"spec_rows": len(clean_spec_table), "packages": len(clean_packages)},
    )
    return row


# ── GET /{id}/highlights ───────────────────────────────────────
@router.get("/{inventory_id}/highlights")
async def get_highlights(
    inventory_id: int,
    current_user=Depends(require_dealership_member),
    session: AsyncSession = Depends(get_session),
    language: Optional[str] = Query(default=None),
):
    row = await session.get(DealershipInventory, inventory_id)
    if not row or row.dealership_id != current_user.dealership_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Inventory item not found.",
        )

    lang = language or current_user.highlights_language or "en"
    if lang not in ("en", "es"):
        lang = "en"

    want_hash = highlights_svc.compute_input_hash(row, lang)
    dq = highlights_svc.data_quality(row)

    # Cache hit: existing row for (inventory_id, language) with the same hash.
    existing = (await session.exec(
        select(InventoryHighlights).where(
            InventoryHighlights.inventory_id == row.id,
            InventoryHighlights.language == lang,
        )
    )).first()
    if existing and existing.input_hash == want_hash:
        await log_activity(
            current_user, "highlights_viewed",
            inventory_id=row.id, meta={"cached": True, "language": lang},
        )
        return {
            "highlights": json.loads(existing.highlights_json or "[]"),
            "language": lang,
            "generated_at": existing.updated_at.isoformat(),
            "data_quality": dq,
            "cached": True,
        }

    # Generate (never cache a failure → 502).
    try:
        result = await highlights_svc.generate_highlights(row, lang, current_user.id)
    except highlights_svc.HighlightsUnavailable:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={"code": "HIGHLIGHTS_UNAVAILABLE"},
        )

    highlights_json = json.dumps(result["highlights"])
    now = datetime.utcnow()

    if existing:
        existing.highlights_json = highlights_json
        existing.input_hash = want_hash
        existing.model = result["model"]
        existing.updated_at = now
        session.add(existing)
        await session.commit()
        await session.refresh(existing)
        saved = existing
    else:
        saved = InventoryHighlights(
            inventory_id=row.id,
            language=lang,
            highlights_json=highlights_json,
            input_hash=want_hash,
            model=result["model"],
            created_at=now,
            updated_at=now,
        )
        session.add(saved)
        try:
            await session.commit()
            await session.refresh(saved)
        except IntegrityError:
            # Concurrency: another rep inserted the same (inventory_id, language)
            # first. Re-read theirs instead of double-inserting.
            await session.rollback()
            saved = (await session.exec(
                select(InventoryHighlights).where(
                    InventoryHighlights.inventory_id == row.id,
                    InventoryHighlights.language == lang,
                )
            )).first()
            if saved is None:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail={"code": "HIGHLIGHTS_UNAVAILABLE"},
                )

    await log_activity(
        current_user, "highlights_viewed",
        inventory_id=row.id, meta={"cached": False, "language": lang},
    )
    return {
        "highlights": json.loads(saved.highlights_json or "[]"),
        "language": lang,
        "generated_at": saved.updated_at.isoformat(),
        "data_quality": dq,
        "cached": False,
    }


# ── GET /{id}/alternatives ─────────────────────────────────────
@router.get("/{inventory_id}/alternatives")
async def get_alternatives(
    inventory_id: int,
    current_user=Depends(require_dealership_member),
    session: AsyncSession = Depends(get_session),
    limit: int = Query(default=5),
):
    row = await session.get(DealershipInventory, inventory_id)
    if not row or row.dealership_id != current_user.dealership_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Inventory item not found.",
        )

    limit = min(max(limit, 1), 10)

    if not row.body_class:
        return {"items": [], "reason": "no_body_class"}
    if row.price is None:
        return {"items": [], "reason": "no_price"}

    items = await find_alternatives(session, row, limit)
    await log_activity(
        current_user, "alternatives_requested",
        inventory_id=row.id, meta={"result_count": len(items)},
    )
    return {"items": items, "reason": None}


# ── GET /{id}/video-photos ─────────────────────────────────────
# Classify this car's photos (cached), order them walkaround-style, and return a
# recommended set + the full usable set for the app's "make a video" screen
# (phase 2 S4). The grouping/caps mirror the extension review flow + /photos/classify:
#   exterior leads with the hero (front 3/4); interior = dashboard/seats/cargo/
#   sunroof; additional = interior_detail + exterior_detail; junk → other (dropped
#   from recommended/all). recommended = exterior→interior→additional capped at 20.
# A sold car is rejected (422 CAR_SOLD) — you can't make a video from a sold car.
_EXTERIOR_LABELS = {
    "exterior_front", "exterior_front_right", "exterior_right",
    "exterior_rear_right", "exterior_rear", "exterior_rear_left",
    "exterior_left", "exterior_front_left",
}
_INTERIOR_LABELS = {"interior_dashboard", "interior_seats", "interior_cargo", "interior_sunroof"}
_ADDITIONAL_LABELS = {"interior_detail", "exterior_detail"}
RECOMMENDED_MAX = 20


@router.get("/{inventory_id}/video-photos")
async def get_video_photos(
    inventory_id: int,
    current_user=Depends(require_dealership_member),
    session: AsyncSession = Depends(get_session),
):
    row = await session.get(DealershipInventory, inventory_id)
    if not row or row.dealership_id != current_user.dealership_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Inventory item not found.",
        )
    if row.status != "active":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "CAR_SOLD"},
        )

    try:
        photos = json.loads(row.photo_urls) if row.photo_urls else []
    except (ValueError, TypeError):
        photos = []
    photos = [p for p in photos if isinstance(p, str) and p.strip()]
    if not photos:
        return {"recommended": [], "all": [], "groups": {
            "exterior": [], "interior": [], "additional": [], "other": []},
            "classified": []}

    classified = await classify_photos_batch(
        photo_urls=photos, max_photos=30, concurrency=3, user_id=current_user.id,
    )
    sorted_photos = sort_into_walkaround(classified)

    exterior = [p["url"] for p in
                lead_with_hero([p for p in sorted_photos if p["label"] in _EXTERIOR_LABELS])]
    interior = [p["url"] for p in sorted_photos if p["label"] in _INTERIOR_LABELS]
    additional = [p["url"] for p in sorted_photos if p["label"] in _ADDITIONAL_LABELS]
    other = [p["url"] for p in sorted_photos if p["label"] == "other"]

    # Usable photos in review order; recommended = the first 20 (exterior → interior
    # → additional), the default selection the pipeline will cap further by duration.
    all_usable = exterior + interior + additional
    recommended = all_usable[:RECOMMENDED_MAX]

    await log_activity(
        current_user, "video_photos_requested",
        inventory_id=row.id,
        meta={"usable": len(all_usable), "recommended": len(recommended)},
    )
    return {
        "recommended": recommended,
        "all": all_usable,
        "groups": {
            "exterior": exterior, "interior": interior,
            "additional": additional, "other": other,
        },
        "classified": classified,
    }
