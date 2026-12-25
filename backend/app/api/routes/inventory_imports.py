"""
Phase 2 inventory management endpoints — imports, CSV, price labels, sticker.

Two thin router layers call ONE set of handler functions (h_*), so manager and
admin behave identically:
  * manager router  — prefix /dealership/inventory, scope = current_user's own
    dealership, write access gated by require_inventory_manager (reps → 403).
  * admin router    — prefix /admin/dealerships/{dealership_id}, scope from the
    path, gated by get_current_admin.

The manager routes NEVER accept a dealership_id from the request (same invariant
as /manager). Reads (search/get) still live in inventory.py (reps may read); the
admin read mirrors are here.

Python 3.9 typing (#46). No slowapi here (avoids #70/#71). Naive UTC (#24).
"""
import csv
import io
import json
from datetime import datetime
from typing import List, Optional
from urllib.parse import urlparse

from fastapi import (
    APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query,
    UploadFile,
)
from pydantic import BaseModel
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.database import get_session
from app.core.dealership_access import require_inventory_manager
from app.core.security import get_current_admin
from app.models.dealership import Dealership
from app.models.dealership_inventory import DealershipInventory
from app.models.inventory_csv_mapping import InventoryCsvMapping
from app.models.inventory_import import InventoryImport
from app.models.price_label_rule import DealershipPriceLabelRule
from app.models.user import User
from app.services import inventory_import as imp
from app.services.config_access import _bare_domain, get_config_access

router = APIRouter(prefix="/dealership/inventory", tags=["dealership-inventory"])
admin_router = APIRouter(prefix="/admin/dealerships/{dealership_id}",
                         tags=["admin-inventory"])

MAX_VEHICLES_PER_BATCH = 50
CSV_MAX_BYTES = 5 * 1024 * 1024
CSV_MAX_ROWS = 2000
VALID_SOURCES = {"page_sync", "full_scan", "csv", "feed"}
PRICE_KINDS = imp.PRICE_KINDS


# ── Shared loaders ────────────────────────────────────────────────
async def _load_dealership(session: AsyncSession, dealership_id: int) -> Dealership:
    d = await session.get(Dealership, dealership_id)
    if not d:
        raise HTTPException(status_code=404, detail="Dealership not found.")
    return d


async def _load_import(session: AsyncSession, dealership_id: int, import_id: int) -> InventoryImport:
    rec = await session.get(InventoryImport, import_id)
    if not rec or rec.dealership_id != dealership_id:
        raise HTTPException(status_code=404, detail="Import not found.")
    return rec


def _host_of(url) -> Optional[str]:
    if not url:
        return None
    host = urlparse(str(url)).hostname
    return _bare_domain(host) if host else _bare_domain(url)


# ── Request shapes ────────────────────────────────────────────────
class CreateImportIn(BaseModel):
    source: str = "full_scan"


class VehiclesIn(BaseModel):
    vehicles: List[dict]
    page_url: Optional[str] = None


class FinishIn(BaseModel):
    complete: bool = False
    pages_expected: Optional[int] = None
    pages_done: Optional[int] = None


class ConfirmSoldIn(BaseModel):
    mark_sold: bool = False


class LabelRuleIn(BaseModel):
    condition: str
    normalized_label: str
    kind: str = "unknown"
    is_advertised: bool = False


class PriceLabelsIn(BaseModel):
    labels: List[LabelRuleIn]


class StickerIn(BaseModel):
    template: str
    condition: Optional[str] = None  # 'new' | 'used' | 'all'


class CsvMappingIn(BaseModel):
    mapping: dict


# ── Handlers (dealership + actor already resolved) ────────────────
async def h_create_import(session, dealership, actor_id, source) -> dict:
    src = (source or "full_scan").strip().lower()
    if src not in VALID_SOURCES:
        raise HTTPException(422, detail=f"Invalid source (one of {sorted(VALID_SOURCES)}).")
    now = datetime.utcnow()
    rec = InventoryImport(
        dealership_id=dealership.id, source=src, started_by=actor_id,
        started_at=now, status="in_progress",
    )
    session.add(rec)
    await session.commit()
    await session.refresh(rec)
    return {"import_id": rec.id, "source": rec.source, "status": rec.status,
            "started_at": rec.started_at.isoformat()}


async def _allowed_bare_for(session, actor_user) -> set:
    ca = await get_config_access(actor_user, session)
    return {_bare_domain(d) for d in ca["allowed_config_domains"] if _bare_domain(d)}


async def h_import_vehicles(session, dealership, actor_user, import_id, vehicles,
                            page_url, *, enforce_domain: bool) -> dict:
    rec = await _load_import(session, dealership.id, import_id)
    if rec.status != "in_progress":
        raise HTTPException(409, detail={"code": "IMPORT_NOT_OPEN", "status": rec.status})
    if len(vehicles) > MAX_VEHICLES_PER_BATCH:
        raise HTTPException(422, detail=f"Too many vehicles (max {MAX_VEHICLES_PER_BATCH}).")

    allowed_bare = None
    host_fn = None
    if enforce_domain:
        allowed_bare = await _allowed_bare_for(session, actor_user)
        host_fn = _host_of
        # The page's own host must be allowed → else 403 the whole batch.
        if page_url:
            ph = _host_of(page_url)
            if not ph or ph not in allowed_bare:
                raise HTTPException(403, detail={"code": "DOMAIN_NOT_ALLOWED", "domain": ph})

    res = await imp.apply_batch(
        session, dealership, vehicles, rec.id, actor_user.id, rec.source,
        allowed_bare=allowed_bare, host_of=host_fn,
    )

    # Accumulate the running counts on the import record.
    rec.received += res["received"]
    rec.created += res["created"]
    rec.updated += res["updated"]
    rec.reactivated += res["reactivated"]
    rec.skipped += len(res["skipped"])
    session.add(rec)
    await session.commit()

    if res["row_ids"]:
        # NHTSA decode is queued by the route (needs BackgroundTasks).
        res["_nhtsa_ids"] = res["row_ids"]
    return {
        "import_id": rec.id,
        "received": res["received"], "created": res["created"],
        "updated": res["updated"], "reactivated": res["reactivated"],
        "skipped": res["skipped"], "had_unknown": res["had_unknown"],
        "_nhtsa_ids": res["row_ids"],
    }


def _summary_text(created, updated, reactivated, missing, sanity_blocked) -> str:
    if sanity_blocked:
        return ("This scan found far fewer cars than last time. The dealer's website "
                "may have changed. Nothing was marked sold.")
    found = created + updated + reactivated
    base = f"{found} cars found: {created} new, {updated} updated"
    if reactivated:
        base += f", {reactivated} back in stock"
    base += "."
    if missing:
        base += f" {missing} car{'s' if missing != 1 else ''} are no longer listed. Mark them sold?"
    return base


async def h_finish_import(session, dealership, actor_id, import_id, complete) -> dict:
    rec = await _load_import(session, dealership.id, import_id)
    if rec.status not in ("in_progress",):
        raise HTTPException(409, detail={"code": "IMPORT_NOT_OPEN", "status": rec.status})

    fin = await imp.finish_import(session, rec, dealership, bool(complete))

    missing_cars = []
    if fin["status"] == "awaiting_confirmation" and fin["missing_ids"]:
        rows = (await session.exec(
            select(DealershipInventory).where(
                DealershipInventory.id.in_(fin["missing_ids"])
            )
        )).all()
        for r in rows:
            missing_cars.append({
                "id": r.id, "year": r.year, "make": r.make, "model": r.model,
                "trim": r.trim, "stock_number": r.stock_number, "vin": r.vin,
            })

    return {
        "import_id": rec.id,
        "status": fin["status"],
        "complete": rec.complete,
        "counts": {
            "received": rec.received, "created": rec.created, "updated": rec.updated,
            "reactivated": rec.reactivated, "skipped": rec.skipped,
            "missing": fin["missing_count"],
        },
        "seen_count": fin["seen_count"],
        "total_active": fin["total_active"],
        "sanity_blocked": fin["sanity_blocked"],
        "missing_cars": missing_cars,
        "summary_text": _summary_text(
            rec.created, rec.updated, rec.reactivated,
            fin["missing_count"], fin["sanity_blocked"],
        ),
    }


async def h_confirm_sold(session, dealership, actor_id, import_id, mark_sold) -> dict:
    rec = await _load_import(session, dealership.id, import_id)
    if rec.status != "awaiting_confirmation":
        raise HTTPException(409, detail={"code": "NOT_AWAITING_CONFIRMATION", "status": rec.status})
    res = await imp.confirm_sold(session, rec, bool(mark_sold), actor_id)
    return {"import_id": rec.id, "status": res["status"], "marked_sold": res["marked_sold"]}


def _user_label(u) -> Optional[str]:
    if u is None:
        return None
    return u.full_name or u.email


async def h_import_history(session, dealership, limit=50) -> dict:
    rows = (await session.exec(
        select(InventoryImport).where(
            InventoryImport.dealership_id == dealership.id
        ).order_by(InventoryImport.started_at.desc()).limit(min(max(limit, 1), 100))
    )).all()

    # Resolve "who" (started_by / confirmed_by) to names in one batched lookup.
    user_ids = {r.started_by for r in rows if r.started_by} | \
               {r.confirmed_by for r in rows if r.confirmed_by}
    users = {}
    if user_ids:
        for u in (await session.exec(
            select(User).where(User.id.in_(user_ids))
        )).all():
            users[u.id] = u

    # For any awaiting-confirmation import, resolve its missing cars so the dashboard
    # can render the same Yes/No sold step as the extension/CSV flow does in-session.
    missing_by_import = {}
    all_missing_ids = set()
    awaiting = [r for r in rows if r.status == "awaiting_confirmation" and r.missing_ids_json]
    for r in awaiting:
        try:
            ids = json.loads(r.missing_ids_json) or []
        except (ValueError, TypeError):
            ids = []
        missing_by_import[r.id] = ids
        all_missing_ids.update(ids)
    cars_by_id = {}
    if all_missing_ids:
        for c in (await session.exec(
            select(DealershipInventory).where(
                DealershipInventory.id.in_(all_missing_ids)
            )
        )).all():
            cars_by_id[c.id] = c

    items = []
    for r in rows:
        item = {
            "id": r.id, "source": r.source, "started_by": r.started_by,
            "started_by_name": _user_label(users.get(r.started_by)),
            "started_at": r.started_at.isoformat() if r.started_at else None,
            "finished_at": r.finished_at.isoformat() if r.finished_at else None,
            "complete": r.complete, "status": r.status,
            "received": r.received, "created": r.created, "updated": r.updated,
            "reactivated": r.reactivated, "skipped": r.skipped, "missing": r.missing,
            "confirmed_by": r.confirmed_by,
            "confirmed_by_name": _user_label(users.get(r.confirmed_by)),
            "confirmed_at": r.confirmed_at.isoformat() if r.confirmed_at else None,
        }
        if r.status == "awaiting_confirmation":
            missing_cars = []
            for cid in missing_by_import.get(r.id, []):
                c = cars_by_id.get(cid)
                if c:
                    missing_cars.append({
                        "id": c.id, "year": c.year, "make": c.make, "model": c.model,
                        "trim": c.trim, "stock_number": c.stock_number, "vin": c.vin,
                    })
            item["missing_cars"] = missing_cars
            item["summary_text"] = _summary_text(
                r.created, r.updated, r.reactivated, r.missing, False
            )
        items.append(item)
    return {"items": items}


# ── Price labels ──────────────────────────────────────────────────
async def h_price_labels_get(session, dealership) -> dict:
    rules = (await session.exec(
        select(DealershipPriceLabelRule).where(
            DealershipPriceLabelRule.dealership_id == dealership.id
        )
    )).all()

    # Aggregate example amount + car count per (condition, normalized_label) from
    # the active cars' stored price lines.
    cars = (await session.exec(
        select(DealershipInventory).where(
            DealershipInventory.dealership_id == dealership.id,
            DealershipInventory.status == "active",
        )
    )).all()
    agg = {}  # (condition, nlabel) -> {count, example}
    for c in cars:
        cond = c.condition
        for ln in imp.parse_price_lines(c):
            nlabel = imp.normalize_label(ln.get("label"))
            if not nlabel or cond not in ("new", "used"):
                continue
            key = (cond, nlabel)
            a = agg.setdefault(key, {"count": 0, "example": None})
            a["count"] += 1
            if a["example"] is None and ln.get("amount") is not None:
                a["example"] = ln["amount"]

    items = []
    for r in rules:
        key = (r.condition, r.normalized_label)
        a = agg.get(key, {"count": 0, "example": None})
        items.append({
            "id": r.id, "condition": r.condition,
            "normalized_label": r.normalized_label,
            "display_label": r.display_label or r.normalized_label,
            "kind": r.kind, "is_advertised": r.is_advertised,
            "approved": r.approved_at is not None,
            "car_count": a["count"], "example_amount": a["example"],
        })
    # Labels seen on cars but with no rule yet (defensive — ensure_label_rules
    # normally creates them during import).
    known = {(r.condition, r.normalized_label) for r in rules}
    for (cond, nlabel), a in agg.items():
        if (cond, nlabel) not in known:
            items.append({
                "id": None, "condition": cond, "normalized_label": nlabel,
                "display_label": nlabel, "kind": "unknown", "is_advertised": False,
                "approved": False, "car_count": a["count"], "example_amount": a["example"],
            })

    items.sort(key=lambda x: (x["condition"], x["normalized_label"]))
    return {
        "labels": items,
        "pricing_approved": bool(dealership.pricing_approved),
        "has_unknown": any(i["kind"] == "unknown" for i in items),
    }


async def h_price_labels_put(session, dealership, actor_id, labels: List[LabelRuleIn]) -> dict:
    # Validate kinds + at most one advertised per condition.
    adv_by_cond = {}
    for l in labels:
        cond = (l.condition or "").strip().lower()
        if cond not in ("new", "used"):
            raise HTTPException(422, detail=f"Invalid condition '{l.condition}' (new|used).")
        if l.kind not in PRICE_KINDS:
            raise HTTPException(422, detail=f"Invalid kind '{l.kind}'.")
        if l.is_advertised:
            adv_by_cond[cond] = adv_by_cond.get(cond, 0) + 1
    for cond, n in adv_by_cond.items():
        if n > 1:
            raise HTTPException(422, detail=f"Only one advertised label allowed for '{cond}'.")

    now = datetime.utcnow()
    existing = {
        (r.condition, r.normalized_label): r
        for r in (await session.exec(
            select(DealershipPriceLabelRule).where(
                DealershipPriceLabelRule.dealership_id == dealership.id
            )
        )).all()
    }

    touched_conditions = set()
    for l in labels:
        cond = l.condition.strip().lower()
        nlabel = imp.normalize_label(l.normalized_label) or l.normalized_label.strip().lower()
        touched_conditions.add(cond)
        rule = existing.get((cond, nlabel))
        if rule is None:
            rule = DealershipPriceLabelRule(
                dealership_id=dealership.id, condition=cond,
                normalized_label=nlabel, display_label=l.normalized_label[:120],
                created_at=now,
            )
            existing[(cond, nlabel)] = rule
        rule.kind = l.kind
        rule.is_advertised = l.is_advertised
        rule.approved_by = actor_id
        rule.approved_at = now
        rule.updated_at = now
        session.add(rule)

    # Enforce exactly-one advertised per touched condition: unset any OTHER rule's
    # advertised flag in that condition that wasn't just set.
    just_advertised = {(l.condition.strip().lower(),
                        imp.normalize_label(l.normalized_label) or l.normalized_label.strip().lower())
                       for l in labels if l.is_advertised}
    for (cond, nlabel), rule in existing.items():
        if cond in touched_conditions and rule.is_advertised and (cond, nlabel) not in just_advertised:
            rule.is_advertised = False
            rule.updated_at = now
            session.add(rule)

    # pricing_approved = at least one advertised rule now exists for the dealership.
    any_advertised = any(r.is_advertised for r in existing.values())
    dealership.pricing_approved = any_advertised
    session.add(dealership)
    await session.commit()

    recomputed = await _recompute_prices(session, dealership)
    return {"ok": True, "pricing_approved": dealership.pricing_approved,
            "cars_recomputed": recomputed}


async def _recompute_prices(session, dealership) -> int:
    """Re-map every car's stored price lines through the current rules and update
    price/msrp/price_lines_json. Returns the number of cars updated."""
    rules_by_cond = await imp.load_rules_by_condition(session, dealership.id)
    pricing_approved = bool(dealership.pricing_approved)
    cars = (await session.exec(
        select(DealershipInventory).where(
            DealershipInventory.dealership_id == dealership.id,
            DealershipInventory.price_lines_json.is_not(None),
        )
    )).all()
    now = datetime.utcnow()
    n = 0
    for c in cars:
        lines = imp.parse_price_lines(c)
        if not lines:
            continue
        mapped, price, msrp, _ = imp.map_price_lines(
            c.condition, lines, rules_by_cond, pricing_approved, c.price,
        )
        c.price_lines_json = json.dumps(mapped)
        if price is not None:
            c.price = price
        if msrp is not None:
            c.msrp = msrp
        c.updated_at = now
        session.add(c)
        n += 1
    await session.commit()
    return n


# ── Window sticker (admin only) ───────────────────────────────────
async def h_sticker_put(session, dealership, template, condition) -> dict:
    t = (template or "").strip()
    if "{vin}" not in t:
        raise HTTPException(422, detail="Template must contain the {vin} placeholder.")
    if not t.lower().startswith("https://"):
        raise HTTPException(422, detail="Template URL must be https.")
    cond = (condition or "").strip().lower() or None
    if cond and cond not in ("new", "used", "all"):
        raise HTTPException(422, detail="condition must be new, used, or all.")
    dealership.window_sticker_url_template = t[:500]
    dealership.window_sticker_condition = cond
    session.add(dealership)
    await session.commit()
    return {"ok": True, "window_sticker_url_template": t[:500],
            "window_sticker_condition": cond}


# ── CSV ───────────────────────────────────────────────────────────
def _read_csv(file_bytes: bytes):
    if len(file_bytes) > CSV_MAX_BYTES:
        raise HTTPException(413, detail=f"CSV too large (max {CSV_MAX_BYTES // (1024*1024)} MB).")
    text = file_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    headers = reader.fieldnames or []
    rows = []
    for i, r in enumerate(reader):
        if i >= CSV_MAX_ROWS:
            raise HTTPException(413, detail=f"Too many rows (max {CSV_MAX_ROWS}).")
        rows.append(r)
    return headers, rows


async def h_csv_preview(session, dealership, file_bytes) -> dict:
    headers, rows = _read_csv(file_bytes)
    if not headers:
        raise HTTPException(422, detail="No header row found in the CSV.")
    saved = (await session.exec(
        select(InventoryCsvMapping).where(
            InventoryCsvMapping.dealership_id == dealership.id
        )
    )).first()
    if saved and saved.mapping_json:
        try:
            mapping = json.loads(saved.mapping_json)
        except (ValueError, TypeError):
            mapping = imp.guess_csv_mapping(headers)
    else:
        mapping = imp.guess_csv_mapping(headers)
    return {
        "headers": headers,
        "sample_rows": rows[:5],
        "mapping": mapping,
        "row_count": len(rows),
        "has_saved_mapping": bool(saved and saved.mapping_json),
    }


async def h_csv_mapping_put(session, dealership, actor_id, mapping) -> dict:
    saved = (await session.exec(
        select(InventoryCsvMapping).where(
            InventoryCsvMapping.dealership_id == dealership.id
        )
    )).first()
    now = datetime.utcnow()
    if saved is None:
        saved = InventoryCsvMapping(dealership_id=dealership.id, created_at=now)
    saved.mapping_json = json.dumps(mapping)
    saved.updated_by = actor_id
    saved.updated_at = now
    session.add(saved)
    await session.commit()
    return {"ok": True}


async def h_csv_import(session, dealership, actor_user, file_bytes, mapping) -> dict:
    headers, rows = _read_csv(file_bytes)
    if not headers:
        raise HTTPException(422, detail="No header row found in the CSV.")
    if mapping is None:
        saved = (await session.exec(
            select(InventoryCsvMapping).where(
                InventoryCsvMapping.dealership_id == dealership.id
            )
        )).first()
        mapping = json.loads(saved.mapping_json) if (saved and saved.mapping_json) \
            else imp.guess_csv_mapping(headers)

    vehicles = [imp.apply_csv_mapping(r, mapping) for r in rows]

    now = datetime.utcnow()
    rec = InventoryImport(
        dealership_id=dealership.id, source="csv", started_by=actor_user.id,
        started_at=now, status="in_progress",
    )
    session.add(rec)
    await session.commit()
    await session.refresh(rec)

    nhtsa_ids = []
    for i in range(0, len(vehicles), MAX_VEHICLES_PER_BATCH):
        chunk = vehicles[i:i + MAX_VEHICLES_PER_BATCH]
        res = await imp.apply_batch(
            session, dealership, chunk, rec.id, actor_user.id, "csv",
        )
        rec.received += res["received"]
        rec.created += res["created"]
        rec.updated += res["updated"]
        rec.reactivated += res["reactivated"]
        rec.skipped += len(res["skipped"])
        nhtsa_ids.extend(res["row_ids"])
    session.add(rec)
    await session.commit()

    fin = await h_finish_import(session, dealership, actor_user.id, rec.id, complete=True)
    fin["_nhtsa_ids"] = nhtsa_ids
    return fin


# ── Admin read mirrors ────────────────────────────────────────────
async def h_list_inventory(session, dealership, q, condition, status_param, limit, offset) -> dict:
    rows, total = await imp.query_inventory(
        session, dealership.id, q, condition, status_param, limit, offset
    )
    items = [imp.item_dict(dealership, r) for r in rows]
    return {"items": items, "total": total,
            "inventory_updated_at": dealership.inventory_updated_at.isoformat()
            if dealership.inventory_updated_at else None}


# ══════════════════════════════════════════════════════════════════
# MANAGER ROUTES (prefix /dealership/inventory)
# ══════════════════════════════════════════════════════════════════
@router.post("/imports")
async def create_import(
    payload: CreateImportIn,
    current_user=Depends(require_inventory_manager),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, current_user.dealership_id)
    return await h_create_import(session, d, current_user.id, payload.source)


@router.post("/imports/{import_id}/vehicles")
async def import_vehicles(
    import_id: int,
    payload: VehiclesIn,
    background_tasks: BackgroundTasks,
    current_user=Depends(require_inventory_manager),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, current_user.dealership_id)
    res = await h_import_vehicles(
        session, d, current_user, import_id, payload.vehicles, payload.page_url,
        enforce_domain=True,
    )
    if res.get("_nhtsa_ids"):
        background_tasks.add_task(imp.nhtsa_fill_inventory, res["_nhtsa_ids"])
    res.pop("_nhtsa_ids", None)
    return res


@router.post("/imports/{import_id}/finish")
async def finish_import_route(
    import_id: int,
    payload: FinishIn,
    current_user=Depends(require_inventory_manager),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, current_user.dealership_id)
    return await h_finish_import(session, d, current_user.id, import_id, payload.complete)


@router.post("/imports/{import_id}/confirm-sold")
async def confirm_sold_route(
    import_id: int,
    payload: ConfirmSoldIn,
    current_user=Depends(require_inventory_manager),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, current_user.dealership_id)
    return await h_confirm_sold(session, d, current_user.id, import_id, payload.mark_sold)


@router.get("/imports")
async def import_history(
    current_user=Depends(require_inventory_manager),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, current_user.dealership_id)
    return await h_import_history(session, d)


@router.get("/price-labels")
async def price_labels_get(
    current_user=Depends(require_inventory_manager),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, current_user.dealership_id)
    return await h_price_labels_get(session, d)


@router.put("/price-labels")
async def price_labels_put(
    payload: PriceLabelsIn,
    current_user=Depends(require_inventory_manager),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, current_user.dealership_id)
    return await h_price_labels_put(session, d, current_user.id, payload.labels)


@router.post("/csv/preview")
async def csv_preview(
    file: UploadFile = File(...),
    current_user=Depends(require_inventory_manager),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, current_user.dealership_id)
    return await h_csv_preview(session, d, await file.read())


@router.put("/csv/mapping")
async def csv_mapping_put(
    payload: CsvMappingIn,
    current_user=Depends(require_inventory_manager),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, current_user.dealership_id)
    return await h_csv_mapping_put(session, d, current_user.id, payload.mapping)


@router.post("/csv/import")
async def csv_import(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    mapping: Optional[str] = Form(default=None),
    current_user=Depends(require_inventory_manager),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, current_user.dealership_id)
    mp = json.loads(mapping) if mapping else None
    res = await h_csv_import(session, d, current_user, await file.read(), mp)
    if res.get("_nhtsa_ids"):
        background_tasks.add_task(imp.nhtsa_fill_inventory, res["_nhtsa_ids"])
    res.pop("_nhtsa_ids", None)
    return res


# ══════════════════════════════════════════════════════════════════
# ADMIN ROUTES (prefix /admin/dealerships/{dealership_id})
# ══════════════════════════════════════════════════════════════════
@admin_router.post("/inventory/imports")
async def admin_create_import(
    dealership_id: int,
    payload: CreateImportIn,
    _admin=Depends(get_current_admin),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, dealership_id)
    return await h_create_import(session, d, _admin.id, payload.source)


@admin_router.post("/inventory/imports/{import_id}/vehicles")
async def admin_import_vehicles(
    dealership_id: int,
    import_id: int,
    payload: VehiclesIn,
    background_tasks: BackgroundTasks,
    _admin=Depends(get_current_admin),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, dealership_id)
    # Admin is not a dealership member → no config-domain allow-list; skip the
    # domain check (admin is trusted to pick the right dealership).
    res = await h_import_vehicles(
        session, d, _admin, import_id, payload.vehicles, payload.page_url,
        enforce_domain=False,
    )
    if res.get("_nhtsa_ids"):
        background_tasks.add_task(imp.nhtsa_fill_inventory, res["_nhtsa_ids"])
    res.pop("_nhtsa_ids", None)
    return res


@admin_router.post("/inventory/imports/{import_id}/finish")
async def admin_finish_import(
    dealership_id: int,
    import_id: int,
    payload: FinishIn,
    _admin=Depends(get_current_admin),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, dealership_id)
    return await h_finish_import(session, d, _admin.id, import_id, payload.complete)


@admin_router.post("/inventory/imports/{import_id}/confirm-sold")
async def admin_confirm_sold(
    dealership_id: int,
    import_id: int,
    payload: ConfirmSoldIn,
    _admin=Depends(get_current_admin),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, dealership_id)
    return await h_confirm_sold(session, d, _admin.id, import_id, payload.mark_sold)


@admin_router.get("/inventory/imports")
async def admin_import_history(
    dealership_id: int,
    _admin=Depends(get_current_admin),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, dealership_id)
    return await h_import_history(session, d)


@admin_router.get("/inventory")
async def admin_list_inventory(
    dealership_id: int,
    _admin=Depends(get_current_admin),
    session: AsyncSession = Depends(get_session),
    q: Optional[str] = Query(default=None),
    condition: Optional[str] = Query(default=None),
    status_param: Optional[str] = Query(default=None, alias="status"),
    limit: int = Query(default=50),
    offset: int = Query(default=0),
):
    d = await _load_dealership(session, dealership_id)
    return await h_list_inventory(session, d, q, condition, status_param, limit, offset)


@admin_router.get("/price-labels")
async def admin_price_labels_get(
    dealership_id: int,
    _admin=Depends(get_current_admin),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, dealership_id)
    return await h_price_labels_get(session, d)


@admin_router.put("/price-labels")
async def admin_price_labels_put(
    dealership_id: int,
    payload: PriceLabelsIn,
    _admin=Depends(get_current_admin),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, dealership_id)
    return await h_price_labels_put(session, d, _admin.id, payload.labels)


@admin_router.post("/inventory/csv/preview")
async def admin_csv_preview(
    dealership_id: int,
    file: UploadFile = File(...),
    _admin=Depends(get_current_admin),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, dealership_id)
    return await h_csv_preview(session, d, await file.read())


@admin_router.put("/inventory/csv/mapping")
async def admin_csv_mapping_put(
    dealership_id: int,
    payload: CsvMappingIn,
    _admin=Depends(get_current_admin),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, dealership_id)
    return await h_csv_mapping_put(session, d, _admin.id, payload.mapping)


@admin_router.post("/inventory/csv/import")
async def admin_csv_import(
    dealership_id: int,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    mapping: Optional[str] = Form(default=None),
    _admin=Depends(get_current_admin),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, dealership_id)
    mp = json.loads(mapping) if mapping else None
    res = await h_csv_import(session, d, _admin, await file.read(), mp)
    if res.get("_nhtsa_ids"):
        background_tasks.add_task(imp.nhtsa_fill_inventory, res["_nhtsa_ids"])
    res.pop("_nhtsa_ids", None)
    return res


@admin_router.put("/window-sticker")
async def admin_window_sticker_put(
    dealership_id: int,
    payload: StickerIn,
    _admin=Depends(get_current_admin),
    session: AsyncSession = Depends(get_session),
):
    d = await _load_dealership(session, dealership_id)
    return await h_sticker_put(session, d, payload.template, payload.condition)
