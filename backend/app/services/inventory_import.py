"""
One inventory import service — every source goes through it (phase 2).

A page sync, a full scan, a CSV upload and (later) a feed all call the same
functions so pricing, the sold rules and the upsert behave identically:

  1. normalize a vehicle dict                     (normalize_vehicle)
  2. map its price lines through the label rules  (map_price_lines)
  3. set `price` per the pricing rules            (never by subtraction)
  4. upsert on (dealership_id, VIN), non-null-wins (upsert_vehicle)
  5. reactivate a sold car automatically
  6. keep raw_json
  7. queue the NHTSA decode (the route adds the BackgroundTask)

Pricing rules (compliance-critical — see the phase-2 instructions / DECISIONS.md):
  * `price` is the ONE approved advertised line's amount. NEVER computed by
    subtracting discounts/rebates/fees.
  * `conditional` lines (military, college grad, "with dealer financing", …) are
    stored for display only and never reduce any price.
  * Until a dealership's labels are approved (`dealership.pricing_approved`),
    `price` keeps today's behavior — the submitted advertised price (the card
    price selector) — and the dealership stays flagged "pricing not approved yet".
  * A label never seen before is stored with kind='unknown' (never guessed); the
    dashboard surfaces unknown/unapproved labels for review.

All datetimes naive UTC (bug #24). Python 3.9 typing (#46).
"""
import json
import re
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from datetime import timedelta

import sqlalchemy as sa
from sqlalchemy import and_, case, func, or_
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.dealership import Dealership
from app.models.dealership_inventory import DealershipInventory
from app.models.price_label_rule import DealershipPriceLabelRule
from app.services.body_style import normalize_body_style

VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
PRICE_KINDS = {"msrp", "discount", "rebate", "fee", "conditional", "final", "unknown"}


# ── Parsing helpers (shared with the inventory route) ─────────────
def parse_int(val) -> Optional[int]:
    """Parse '$27,297' / '12,345 mi' / 27297 → non-negative int; unparseable → None."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val)
    s = str(val).strip()
    if not s:
        return None
    s = s.split(".")[0]  # whole units only
    digits = re.sub(r"[^\d]", "", s)
    if not digits:
        return None
    try:
        return int(digits)
    except ValueError:
        return None


def parse_signed_int(val) -> Optional[int]:
    """Like parse_int but preserves a leading minus / parentheses (for discount lines
    shown as '-$901' or '($901)'). Used only for price-line display amounts."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return int(val)
    s = str(val).strip()
    neg = s.startswith("-") or (s.startswith("(") and s.endswith(")"))
    base = parse_int(s)
    if base is None:
        return None
    return -base if neg else base


def clean_vin(v) -> Optional[str]:
    if not v:
        return None
    vv = str(v).strip().upper()
    return vv if VIN_RE.match(vv) else None


def strip_url(u) -> Optional[str]:
    """Drop query string + fragment (bug #65)."""
    if not u:
        return None
    s = str(u).strip()
    if not s:
        return None
    s = s.split("#", 1)[0].split("?", 1)[0]
    return s or None


def norm_condition(c) -> Optional[str]:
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


def normalize_label(label) -> Optional[str]:
    """Lowercase + whitespace-collapse a price label into the rule match key."""
    if label is None:
        return None
    s = re.sub(r"\s+", " ", str(label).strip()).lower()
    # Drop a trailing parenthetical note like "(not required by law)".
    s = re.sub(r"\s*\([^)]*\)\s*$", "", s).strip()
    return s or None


# ── Vehicle normalization ─────────────────────────────────────────
def normalize_vehicle(v: dict) -> dict:
    """
    Turn an arbitrary source vehicle dict into our canonical shape. Accepts the
    extension/CSV field names. Returns a dict with cleaned scalars, a normalized
    `price_lines` list ([{label, amount, kind}]) and `raw` (the original dict).

    `kind` on incoming lines is a *hint* only — map_price_lines overrides it from
    the dealership's approved rules.
    """
    vin = clean_vin(v.get("vin"))
    condition = norm_condition(v.get("condition"))

    lines: List[dict] = []
    for ln in (v.get("price_lines") or []):
        if not isinstance(ln, dict):
            continue
        label = (str(ln.get("label")).strip() if ln.get("label") is not None else None)
        amount = parse_signed_int(ln.get("amount"))
        if not label:
            continue
        kind = ln.get("kind")
        kind = kind if kind in PRICE_KINDS else None
        line = {"label": label, "amount": amount, "kind": kind}
        # Optional grey detail line (e.g. a rebate's "$750 cash back on select …"),
        # captured by the scan from the DDC incentives map (item 2, 2026-12-29).
        detail = ln.get("detail")
        if detail is not None and str(detail).strip():
            line["detail"] = str(detail).strip()[:200]
        lines.append(line)

    photos = v.get("photo_urls")
    photos_list = photos if isinstance(photos, list) and photos else None

    return {
        "vin": vin,
        "condition": condition,
        "fields": {
            "stock_number": (str(v["stock_number"]).strip() if v.get("stock_number") else None),
            "year": v.get("year") if isinstance(v.get("year"), int) else parse_int(v.get("year")),
            "make": (str(v["make"]).strip() if v.get("make") else None),
            "model": (str(v["model"]).strip() if v.get("model") else None),
            "trim": (str(v["trim"]).strip() if v.get("trim") else None),
            "exterior_color": (str(v["exterior_color"]).strip() if v.get("exterior_color") else None),
            "interior_color": (str(v["interior_color"]).strip() if v.get("interior_color") else None),
            "mileage": parse_int(v.get("mileage")),
            "listing_url": strip_url(v.get("listing_url")),
            "carfax_url": strip_url(v.get("carfax_url")),
        },
        "submitted_price": parse_int(v.get("price")),
        "price_lines": lines,
        "photos_list": photos_list,
        "raw": v,
    }


# ── Price-label mapping ───────────────────────────────────────────
async def ensure_label_rules(
    session: AsyncSession,
    dealership_id: int,
    pairs: List[Tuple[str, str, str]],
) -> None:
    """
    Make sure a kind='unknown' rule exists for every (condition, normalized_label)
    pair seen in this import. `pairs` = [(condition, normalized_label, display_label)].
    Uses INSERT … ON CONFLICT DO NOTHING so concurrent imports for the same
    dealership can't collide on the UNIQUE constraint. Never overwrites an existing
    (already-kinded/approved) rule.
    """
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    rows = []
    seen = set()
    now = datetime.utcnow()
    for condition, nlabel, display in pairs:
        if condition not in ("new", "used") or not nlabel:
            continue
        key = (condition, nlabel)
        if key in seen:
            continue
        seen.add(key)
        rows.append({
            "dealership_id": dealership_id,
            "condition": condition,
            "normalized_label": nlabel,
            "display_label": (display or nlabel)[:120],
            "kind": "unknown",
            "is_advertised": False,
            "created_at": now,
            "updated_at": now,
        })
    if not rows:
        return
    stmt = pg_insert(DealershipPriceLabelRule.__table__).values(rows).on_conflict_do_nothing(
        constraint="uq_price_label_rule_dealership_condition_label"
    )
    await session.execute(stmt)


async def load_rules_by_condition(
    session: AsyncSession, dealership_id: int
) -> Dict[str, Dict[str, DealershipPriceLabelRule]]:
    """Return {condition: {normalized_label: rule}} for the dealership."""
    rows = (await session.exec(
        select(DealershipPriceLabelRule).where(
            DealershipPriceLabelRule.dealership_id == dealership_id,
        )
    )).all()
    out: Dict[str, Dict[str, DealershipPriceLabelRule]] = {}
    for r in rows:
        out.setdefault(r.condition, {})[r.normalized_label] = r
    return out


def map_price_lines(
    condition: Optional[str],
    price_lines: List[dict],
    rules_by_cond: Dict[str, Dict[str, DealershipPriceLabelRule]],
    pricing_approved: bool,
    submitted_price: Optional[int],
) -> Tuple[List[dict], Optional[int], Optional[int], bool]:
    """
    Map each price line through the dealership's label rules (read-only — rules must
    already exist, see ensure_label_rules).

    Returns (mapped_lines, price, msrp, had_unknown):
      * mapped_lines: [{label, amount, kind}] in input order, kind from the rule.
      * price: the APPROVED advertised line's amount when pricing_approved and an
        advertised rule matches; otherwise the submitted advertised price (today's
        behavior). NEVER computed by subtraction.
      * msrp: the amount of the first line whose kind resolves to 'msrp'.
      * had_unknown: a label resolved to kind 'unknown'.
    """
    mapped: List[dict] = []
    msrp: Optional[int] = None
    advertised_amount: Optional[int] = None
    had_unknown = False

    rules = rules_by_cond.get(condition, {}) if condition in ("new", "used") else {}

    for ln in price_lines:
        nlabel = normalize_label(ln["label"])
        kind = "unknown"
        is_advertised = False
        rule = rules.get(nlabel) if nlabel else None
        if rule is not None:
            kind = rule.kind if rule.kind in PRICE_KINDS else "unknown"
            is_advertised = bool(rule.is_advertised)
        if kind == "unknown":
            had_unknown = True

        amount = ln.get("amount")
        mapped_line = {"label": ln["label"], "amount": amount, "kind": kind}
        if ln.get("detail"):
            mapped_line["detail"] = ln["detail"]
        mapped.append(mapped_line)

        if kind == "msrp" and msrp is None and amount is not None:
            msrp = abs(amount)
        if is_advertised and advertised_amount is None and amount is not None:
            advertised_amount = abs(amount)

    # Pricing: approved advertised line wins; else today's behavior (submitted).
    price = advertised_amount if (pricing_approved and advertised_amount is not None) else submitted_price
    return mapped, price, msrp, had_unknown


# ── Upsert ────────────────────────────────────────────────────────
async def upsert_vehicle(
    session: AsyncSession,
    dealership_id: int,
    norm: dict,
    import_id: Optional[int],
    user_id: Optional[int],
    source: str,
    now: datetime,
    existing: Optional[DealershipInventory] = None,
) -> Tuple[DealershipInventory, str]:
    """
    Insert or update one vehicle on (dealership_id, vin). Non-null-wins on every
    scalar. Reactivates a sold car (status→active, clears sold_at/sold_reason).
    Writes price/msrp/price_lines_json/raw_json. Returns (row, action) where
    action ∈ 'created' | 'updated' | 'reactivated'.

    Pass `existing` to avoid a per-row lookup when the caller prefetched rows.
    """
    vin = norm["vin"]
    fields = norm["fields"]
    price = norm.get("price")
    msrp = norm.get("msrp")
    mapped_lines = norm.get("mapped_lines") or []

    price_lines_json = json.dumps(mapped_lines) if mapped_lines else None
    raw_json = json.dumps(norm.get("raw")) if norm.get("raw") is not None else None
    photos_json = json.dumps(norm["photos_list"]) if norm.get("photos_list") else None

    incoming = dict(fields)
    incoming["condition"] = norm.get("condition")
    incoming["price"] = price
    incoming["msrp"] = msrp

    row = existing
    if row is None:
        row = (await session.exec(
            select(DealershipInventory).where(
                DealershipInventory.dealership_id == dealership_id,
                DealershipInventory.vin == vin,
            )
        )).first()

    if row is None:
        row = DealershipInventory(
            dealership_id=dealership_id,
            vin=vin,
            source=source,
            status="active",
            synced_by_user_id=user_id,
            last_import_id=import_id,
            first_seen_at=now,
            last_seen_at=now,
            created_at=now,
            updated_at=now,
            photo_urls=photos_json,
            price_lines_json=price_lines_json,
            raw_json=raw_json,
            **{k: v for k, v in incoming.items() if v is not None},
        )
        session.add(row)
        return row, "created"

    action = "updated"
    # Non-null-wins on scalars.
    for field, val in incoming.items():
        if val is not None:
            setattr(row, field, val)
    if photos_json is not None:
        row.photo_urls = photos_json
    if price_lines_json is not None:
        row.price_lines_json = price_lines_json
    if raw_json is not None:
        row.raw_json = raw_json
    row.last_seen_at = now
    row.updated_at = now
    row.synced_by_user_id = user_id
    row.last_import_id = import_id
    # A car that reappears goes back to active (clear the sold markers).
    if row.status == "sold":
        row.status = "active"
        row.sold_at = None
        row.sold_reason = None
        row.removed_at = None
        action = "reactivated"
    session.add(row)
    return row, action


# ── Batch apply (the shared core for every source) ────────────────
async def apply_batch(
    session: AsyncSession,
    dealership: Dealership,
    vehicles: List[dict],
    import_id: Optional[int],
    user_id: Optional[int],
    source: str,
    *,
    allowed_bare: Optional[set] = None,
    host_of=None,
) -> dict:
    """
    Normalize → map price lines → upsert a list of source vehicle dicts.

    When `allowed_bare` + `host_of` are given (page_sync / full_scan), a vehicle
    whose listing_url host isn't allowed is skipped. CSV/feed pass neither.

    Returns {received, created, updated, reactivated, skipped:[{vin,reason}],
    seen_vins:set, row_ids:[int], had_unknown:bool}.
    """
    did = dealership.id
    pricing_approved = bool(dealership.pricing_approved)
    now = datetime.utcnow()

    received = len(vehicles)
    created = updated = reactivated = 0
    skipped: List[dict] = []
    seen_vins: set = set()
    row_ids: List[int] = []
    had_unknown = False

    # Dedup within the batch + validate VIN.
    to_process: List[dict] = []
    for raw in vehicles:
        norm = normalize_vehicle(raw)
        vin = norm["vin"]
        if not vin:
            skipped.append({"vin": (str(raw.get("vin"))[:32] if raw.get("vin") else ""),
                            "reason": "invalid VIN"})
            continue
        if vin in seen_vins:
            skipped.append({"vin": vin, "reason": "duplicate VIN in batch"})
            continue
        if allowed_bare is not None and host_of is not None and norm["fields"]["listing_url"]:
            lhost = host_of(norm["fields"]["listing_url"])
            if not lhost or lhost not in allowed_bare:
                skipped.append({"vin": vin, "reason": "listing_url domain not allowed"})
                continue
        seen_vins.add(vin)
        to_process.append(norm)

    if not to_process:
        return {
            "received": received, "created": 0, "updated": 0, "reactivated": 0,
            "skipped": skipped, "seen_vins": seen_vins, "row_ids": [], "had_unknown": False,
        }

    # Ensure a rule exists for every (condition, label) in this batch, then load
    # the dealership's rules once (read-only mapping below). Concurrency-safe.
    pairs = []
    for norm in to_process:
        cond = norm["condition"]
        for ln in norm["price_lines"]:
            nlabel = normalize_label(ln["label"])
            if nlabel:
                pairs.append((cond, nlabel, ln["label"]))
    if pairs:
        await ensure_label_rules(session, did, pairs)
    rules_by_cond = await load_rules_by_condition(session, did)

    # Prefetch existing rows in one query.
    clean_vins = [n["vin"] for n in to_process]
    existing_rows = (await session.exec(
        select(DealershipInventory).where(
            DealershipInventory.dealership_id == did,
            DealershipInventory.vin.in_(clean_vins),
        )
    )).all()
    existing_by_vin = {r.vin: r for r in existing_rows}

    for norm in to_process:
        mapped, price, msrp, unk = map_price_lines(
            norm["condition"], norm["price_lines"], rules_by_cond,
            pricing_approved, norm["submitted_price"],
        )
        had_unknown = had_unknown or unk
        norm["mapped_lines"] = mapped
        norm["price"] = price
        norm["msrp"] = msrp

        row, action = await upsert_vehicle(
            session, did, norm, import_id, user_id, source, now,
            existing=existing_by_vin.get(norm["vin"]),
        )
        existing_by_vin[norm["vin"]] = row
        if action == "created":
            created += 1
        elif action == "reactivated":
            reactivated += 1
        else:
            updated += 1

    await session.commit()
    row_ids = [existing_by_vin[n["vin"]].id for n in to_process
               if existing_by_vin.get(n["vin"]) and existing_by_vin[n["vin"]].id is not None]

    return {
        "received": received, "created": created, "updated": updated,
        "reactivated": reactivated, "skipped": skipped, "seen_vins": seen_vins,
        "row_ids": row_ids, "had_unknown": had_unknown,
    }


# ── Finish an import: missing list, sanity check, status ──────────
SANITY_MIN_FRACTION = 0.70

_SOLD_REASON_BY_SOURCE = {
    "full_scan": "missing_from_full_scan",
    "csv": "missing_from_csv",
    "feed": "feed_sold_flag",
}


async def finish_import(
    session: AsyncSession,
    import_rec,
    dealership: Dealership,
    complete: bool,
) -> dict:
    """
    Close an import. Computes the missing list (active cars NOT touched by this run),
    applies the <70% sanity block, sets the status and (for a complete run) updates
    dealership.inventory_updated_at.

      page_sync / incomplete       → status 'applied' (add/update only, never sold)
      complete, no missing cars    → 'applied'
      complete, <70% of active     → 'blocked_sanity' (warn; nothing offered)
      complete, missing cars       → 'awaiting_confirmation' (+ missing_ids_json)

    Returns {status, missing_ids, missing_count, seen_count, total_active,
    sanity_blocked, counts:{...}}.
    """
    now = datetime.utcnow()
    import_rec.complete = complete
    import_rec.finished_at = now

    # A page sync and any incomplete run only add/update — never mark sold.
    if import_rec.source == "page_sync" or not complete:
        import_rec.status = "applied"
        session.add(import_rec)
        await session.commit()
        return {
            "status": "applied", "missing_ids": [], "missing_count": 0,
            "seen_count": 0, "total_active": 0, "sanity_blocked": False,
        }

    # Complete full_scan / csv / feed → compute the missing set.
    seen_count = (await session.exec(
        select(func.count()).select_from(DealershipInventory).where(
            DealershipInventory.dealership_id == dealership.id,
            DealershipInventory.status == "active",
            DealershipInventory.last_import_id == import_rec.id,
        )
    )).one()
    missing_rows = (await session.exec(
        select(DealershipInventory.id).where(
            DealershipInventory.dealership_id == dealership.id,
            DealershipInventory.status == "active",
            or_(
                DealershipInventory.last_import_id != import_rec.id,
                DealershipInventory.last_import_id.is_(None),
            ),
        )
    )).all()
    missing_ids = [int(r) for r in missing_rows]
    missing_count = len(missing_ids)
    total_active = seen_count + missing_count

    # A complete scan always refreshes the freshness stamp.
    dealership.inventory_updated_at = now
    session.add(dealership)

    import_rec.missing = missing_count

    sanity_blocked = (
        total_active > 0 and seen_count < SANITY_MIN_FRACTION * total_active
    )
    if sanity_blocked:
        import_rec.status = "blocked_sanity"
        import_rec.missing_ids_json = None
    elif missing_count == 0:
        import_rec.status = "applied"
    else:
        import_rec.status = "awaiting_confirmation"
        import_rec.missing_ids_json = json.dumps(missing_ids)

    session.add(import_rec)
    await session.commit()
    return {
        "status": import_rec.status, "missing_ids": missing_ids,
        "missing_count": missing_count, "seen_count": int(seen_count),
        "total_active": int(total_active), "sanity_blocked": sanity_blocked,
    }


async def confirm_sold(
    session: AsyncSession,
    import_rec,
    mark_sold: bool,
    user_id: Optional[int],
) -> dict:
    """
    Apply (or decline) the sold decision for an awaiting_confirmation import.
    When mark_sold, every still-active missing car is marked sold with the source's
    sold_reason. Returns {status, marked_sold}.
    """
    now = datetime.utcnow()
    import_rec.confirmed_by = user_id
    import_rec.confirmed_at = now

    marked = 0
    if mark_sold:
        try:
            missing_ids = json.loads(import_rec.missing_ids_json or "[]")
        except (ValueError, TypeError):
            missing_ids = []
        reason = _SOLD_REASON_BY_SOURCE.get(import_rec.source, "manual")
        if missing_ids:
            rows = (await session.exec(
                select(DealershipInventory).where(
                    DealershipInventory.id.in_([int(i) for i in missing_ids]),
                    DealershipInventory.dealership_id == import_rec.dealership_id,
                    DealershipInventory.status == "active",
                )
            )).all()
            for r in rows:
                r.status = "sold"
                r.sold_at = now
                r.sold_reason = reason
                r.updated_at = now
                session.add(r)
                marked += 1
        import_rec.status = "sold_confirmed"
    else:
        import_rec.status = "sold_declined"

    session.add(import_rec)
    await session.commit()
    return {"status": import_rec.status, "marked_sold": marked}


# ── Inventory query (search + sold visibility) ────────────────────
SOLD_VISIBLE_DAYS = 60


async def query_inventory(
    session: AsyncSession,
    dealership_id: int,
    q: Optional[str],
    condition: Optional[str],
    status_param: Optional[str],
    limit: int,
    offset: int,
) -> Tuple[List[DealershipInventory], int]:
    """
    Shared inventory search used by the manager and admin reads.

    status_param ∈ 'active' | 'sold' | 'all' | None(default). The default shows
    active cars PLUS cars sold within the last 60 days; an EXACT stock#/VIN match
    always includes older sold cars too. Ranking: exact stock# (0) → stock# prefix
    (1) → VIN full/≥6 suffix (2) → keyword ILIKE across year/make/model/trim, every
    term required (3) → stock# substring anywhere (4). The stock prefix/substring
    matchers let a rep find "K70156A" by typing "K70" as they go (item 7, 2026-12-29).
    """
    limit = min(max(limit, 1), 100)
    offset = max(offset, 0)
    now = datetime.utcnow()
    cutoff = now - timedelta(days=SOLD_VISIBLE_DAYS)

    filters = [DealershipInventory.dealership_id == dealership_id]
    if condition:
        nc = norm_condition(condition)
        if nc:
            filters.append(DealershipInventory.condition == nc)

    # ── search ranking ───────────────────────────────────────────
    rank_expr = None
    exact_id_match = None
    if q and q.strip():
        qs = q.strip()
        qup = qs.upper()
        matchers = []
        rank_whens = []

        stock_col = func.upper(func.coalesce(DealershipInventory.stock_number, ""))
        # Escape LIKE wildcards in the user's text so a literal %/_ can't widen the match.
        qlike = qup.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

        stock_match = stock_col == qup
        matchers.append(stock_match)
        rank_whens.append((stock_match, 0))

        # Partial stock#: a rep types "K70" to find K70156A / K70665 as they go. Only
        # for queries of 2+ chars (a 1-char query would match nearly everything).
        stock_prefix = None
        stock_substr = None
        if len(qup) >= 2:
            stock_prefix = stock_col.like(f"{qlike}%", escape="\\")
            stock_substr = stock_col.like(f"%{qlike}%", escape="\\")
            matchers.append(stock_substr)       # substring covers prefix for the filter
            rank_whens.append((stock_prefix, 1))  # ranked ABOVE vin/keyword (checked first)

        vin_match = None
        if re.match(r"^[A-HJ-NPR-Z0-9]+$", qup) and len(qup) >= 6:
            vin_match = func.upper(DealershipInventory.vin).like(f"%{qup}")
            matchers.append(vin_match)
            rank_whens.append((vin_match, 2))

        terms = qs.split()
        if terms:
            haystack = func.concat_ws(
                " ",
                func.cast(DealershipInventory.year, sa.String),
                DealershipInventory.make,
                DealershipInventory.model,
                DealershipInventory.trim,
            )
            kw_match = and_(*[haystack.ilike(f"%{t}%") for t in terms])
            matchers.append(kw_match)
            rank_whens.append((kw_match, 3))

        # A stock substring that isn't a prefix ranks last (e.g. "70156" → K70156A).
        if stock_substr is not None:
            rank_whens.append((stock_substr, 4))

        filters.append(or_(*matchers))
        rank_expr = case(*rank_whens, else_=5)
        # An exact stock#/VIN match bypasses the sold-recency window.
        exact_id_match = stock_match if vin_match is None else or_(stock_match, vin_match)

    # ── status / sold visibility ─────────────────────────────────
    if status_param == "active":
        filters.append(DealershipInventory.status == "active")
    elif status_param == "sold":
        filters.append(DealershipInventory.status == "sold")
    elif status_param == "all":
        pass  # no status filter
    else:
        # Default: active + sold within 60 days (+ older sold on an exact id match).
        recent_sold = and_(
            DealershipInventory.status == "sold",
            DealershipInventory.sold_at.is_not(None),
            DealershipInventory.sold_at >= cutoff,
        )
        visible = or_(DealershipInventory.status == "active", recent_sold)
        if exact_id_match is not None:
            visible = or_(visible, exact_id_match)
        filters.append(visible)

    total = (await session.exec(
        select(func.count()).select_from(DealershipInventory).where(*filters)
    )).one()

    stmt = select(DealershipInventory).where(*filters)
    if rank_expr is not None:
        stmt = stmt.order_by(rank_expr, DealershipInventory.last_seen_at.desc())
    else:
        stmt = stmt.order_by(DealershipInventory.last_seen_at.desc())
    stmt = stmt.offset(offset).limit(limit)
    rows = (await session.exec(stmt)).all()
    return rows, int(total)


# ── Read-side helpers ─────────────────────────────────────────────
def item_dict(dealership: Dealership, row: DealershipInventory) -> dict:
    """Build the API item: the Read fields + parsed price_lines + window_sticker_url."""
    from app.models.dealership_inventory import DealershipInventoryRead
    d = DealershipInventoryRead.model_validate(row).model_dump()
    d["price_lines"] = parse_price_lines(row)
    d["window_sticker_url"] = window_sticker_url_for(dealership, row)
    return d


def window_sticker_url_for(dealership: Dealership, row: DealershipInventory) -> Optional[str]:
    """Fill the dealership's window_sticker_url_template with the car's VIN when the
    template applies to this car's condition. None when no template, no VIN, or the
    condition doesn't match. The backend NEVER fetches the sticker (Akamai blocks
    server-side fetches) — the client opens the returned link."""
    tmpl = dealership.window_sticker_url_template
    if not tmpl or not row.vin or "{vin}" not in tmpl:
        return None
    cond = dealership.window_sticker_condition
    if cond and cond != "all" and row.condition and cond != row.condition:
        return None
    # If the car has no condition but the template is condition-scoped, be safe and
    # still return it only when the template applies to 'all' or condition unknown.
    return tmpl.replace("{vin}", row.vin)


def parse_price_lines(row: DealershipInventory) -> List[dict]:
    """Parse the stored price_lines_json → [{label, amount, kind}]; [] on any error."""
    if not row.price_lines_json:
        return []
    try:
        data = json.loads(row.price_lines_json)
        return data if isinstance(data, list) else []
    except (ValueError, TypeError):
        return []


# ── CSV auto-mapping ──────────────────────────────────────────────
# header-substring → our field. Order matters: earlier wins for a given header.
_FIELD_HINTS = [
    ("vin", ["vin"]),
    ("stock_number", ["stock", "stk", "stocknumber", "stock #", "stock#"]),
    ("year", ["year", "yr", "model year"]),
    ("make", ["make"]),
    ("model", ["model"]),
    ("trim", ["trim"]),
    ("condition", ["condition", "type", "new/used", "stocktype", "stock type"]),
    ("mileage", ["mileage", "miles", "odometer", "odo"]),
    ("exterior_color", ["exterior color", "ext color", "exterior", "ext. color", "color"]),
    ("interior_color", ["interior color", "int color", "interior", "int. color"]),
    ("carfax_url", ["carfax", "vehicle history", "vhr"]),
    # photo_urls BEFORE listing_url so a "Photo URLs" header isn't stolen by the
    # greedy "url" listing hint (and carfax before both for "CARFAX Link").
    ("photo_urls", ["photo", "photos", "image", "images", "pictures", "picture urls", "photo urls"]),
    ("listing_url", ["listing url", "vdp url", "detail url", "vehicle url", "url", "link"]),
]

# header-substring → price-line kind (for the convenience guess; rules override).
_PRICE_KIND_HINTS = [
    ("msrp", "msrp"), ("sticker", "msrp"), ("retail", "msrp"),
    ("savings", "discount"), ("discount", "discount"), ("off", "discount"),
    ("rebate", "rebate"), ("cash", "rebate"), ("incentive", "rebate"),
    ("fee", "fee"), ("processing", "fee"), ("doc ", "fee"), ("dealer charge", "fee"),
    ("internet", "final"), ("final", "final"), ("sale price", "final"),
    ("our price", "final"), ("selling", "final"), ("advertised", "final"),
]
# A header is a price column if it contains any of these.
_PRICE_WORDS = ["price", "msrp", "savings", "discount", "rebate", "cash",
                "incentive", "fee", "retail", "sticker", "cost"]


def _norm_header(h) -> str:
    return re.sub(r"\s+", " ", str(h or "").strip().lower())


def _guess_kind_for_header(h: str) -> str:
    nh = _norm_header(h)
    for sub, kind in _PRICE_KIND_HINTS:
        if sub in nh:
            return kind
    return "unknown"


def guess_csv_mapping(headers: List[str]) -> dict:
    """
    Auto-guess a CSV column mapping from the header row. Returns
      {"fields": {our_field: header}, "price_lines": [{header, label, kind}]}.
    Every money-looking column becomes a price line (header as the label). A header
    already claimed as a field (e.g. a plain 'price') is NOT double-counted.
    """
    norm_map = {_norm_header(h): h for h in headers if str(h or "").strip()}
    used = set()
    fields: Dict[str, str] = {}

    for field, hints in _FIELD_HINTS:
        for nh, orig in norm_map.items():
            if orig in used:
                continue
            if any(hint in nh for hint in hints):
                # Don't let a price-y 'color' etc. steal a price column; fields here
                # are non-price so they won't overlap with the price scan below.
                fields[field] = orig
                used.add(orig)
                break

    price_lines = []
    for nh, orig in norm_map.items():
        if orig in used:
            continue
        if any(w in nh for w in _PRICE_WORDS):
            price_lines.append({
                "header": orig,
                "label": orig,
                "kind": _guess_kind_for_header(orig),
            })
            used.add(orig)

    return {"fields": fields, "price_lines": price_lines}


def _split_photos(val) -> Optional[List[str]]:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    parts = re.split(r"[|,\s]+", s)
    urls = [p for p in (x.strip() for x in parts) if p]
    return urls or None


def apply_csv_mapping(record: Dict[str, str], mapping: dict) -> dict:
    """
    Turn one CSV record (header→value) into a vehicle dict the import service
    accepts. `price` (submitted advertised) = the 'final'-kind price line's value,
    else the first price line's value. price_lines carry {label, amount, kind}.
    """
    fields = mapping.get("fields", {}) or {}
    out: dict = {}
    for our_field, header in fields.items():
        if header is None:
            continue
        raw = record.get(header)
        if our_field == "photo_urls":
            out["photo_urls"] = _split_photos(raw)
        else:
            out[our_field] = (str(raw).strip() if raw is not None and str(raw).strip() else None)

    lines = []
    submitted_price = None
    final_price = None
    for spec in (mapping.get("price_lines", []) or []):
        header = spec.get("header")
        if not header:
            continue
        raw = record.get(header)
        amount = parse_signed_int(raw)
        if amount is None and (raw is None or not str(raw).strip()):
            continue  # blank price cell → skip the line for this car
        label = spec.get("label") or header
        kind = spec.get("kind") if spec.get("kind") in PRICE_KINDS else None
        lines.append({"label": label, "amount": amount, "kind": kind})
        if kind == "final" and final_price is None and amount is not None:
            final_price = abs(amount)
        if submitted_price is None and amount is not None:
            submitted_price = abs(amount)
    out["price_lines"] = lines
    out["price"] = final_price if final_price is not None else submitted_price
    return out


# ── NHTSA background fill (unchanged behavior, moved here) ─────────
async def nhtsa_fill_inventory(row_ids: List[int]) -> None:
    """Decode each row's VIN and fill NHTSA-derived fields. Fresh session per row;
    failures logged, never raised. Called as a BackgroundTask by the routes."""
    from app.core.database import AsyncSessionLocal
    from app.services.vin_decoder import decode_vin

    for rid in row_ids:
        try:
            async with AsyncSessionLocal() as session:
                row = await session.get(DealershipInventory, rid)
                if not row or row.vehicle_data is not None:
                    continue
                vin = row.vin

            vd = await decode_vin(vin)

            async with AsyncSessionLocal() as session:
                row = await session.get(DealershipInventory, rid)
                if not row:
                    continue
                row.body_style = vd.get("body_style") or row.body_style
                row.body_class = normalize_body_style(row.body_style)
                row.drivetrain = vd.get("drivetrain") or row.drivetrain
                row.fuel_type = vd.get("fuel_type") or row.fuel_type
                row.engine = vd.get("engine") or row.engine
                if row.year is None and vd.get("year"):
                    try:
                        row.year = int(vd["year"])
                    except (ValueError, TypeError):
                        pass
                if row.make is None and vd.get("make"):
                    row.make = vd["make"]
                if row.model is None and vd.get("model"):
                    row.model = vd["model"]
                if row.trim is None and vd.get("trim"):
                    row.trim = vd["trim"]
                row.vehicle_data = json.dumps(vd)
                row.updated_at = datetime.utcnow()
                session.add(row)
                await session.commit()
        except Exception as e:  # noqa: BLE001
            print(f"[inventory NHTSA fill] row {rid}: {e}")
