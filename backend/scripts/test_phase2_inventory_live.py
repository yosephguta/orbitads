"""
Phase 2 — Session 1 LIVE integration test. Seeds two isolated test dealerships
(direct DB), then drives the real HTTP API on http://localhost:8000.

Prereq: the dev backend must be running (uvicorn on :8000) against dealersorbit_dev.
Run from orbitads/backend:

    /usr/bin/python3 -m scripts.test_phase2_inventory_live

Covers the S1 live TEST gate: full import → confirm-sold (yes + sanity-block +
incomplete), reactivation, 60-day / exact-search visibility, practice + alternatives
sold exclusion, rep 403 on every write, admin with dealership_id, a manager of
another dealership → 404, and the CSV preview → mapping → import round trip.

REFUSES to run unless DATABASE_URL is localhost (never touches prod).
"""
import asyncio
import io
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests  # noqa: E402
from dotenv import dotenv_values  # noqa: E402
from sqlmodel import select, delete  # noqa: E402

import importlib, pkgutil  # noqa: E402
import app.models as _models_pkg  # noqa: E402
for _m in pkgutil.iter_modules(_models_pkg.__path__):
    importlib.import_module(f"app.models.{_m.name}")

from app.core.database import AsyncSessionLocal  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.models.dealership import Dealership  # noqa: E402
from app.models.dealership_inventory import DealershipInventory  # noqa: E402
from app.models.inventory_import import InventoryImport  # noqa: E402
from app.models.inventory_csv_mapping import InventoryCsvMapping  # noqa: E402
from app.models.price_label_rule import DealershipPriceLabelRule  # noqa: E402
from app.models.dealership_activity import DealershipActivityEvent  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services import inventory_import as imp  # noqa: E402

BASE = "http://localhost:8000/api/v1"
DOMAIN = "phase2test.example"
MGR_A = "phase2-mgr-a@dealersorbit.test"
MGR_B = "phase2-mgr-b@dealersorbit.test"
REP_A = "phase2-rep-a@dealersorbit.test"
PW = "phase2pass123"
ADMIN_EMAIL = "admin@dealersorbit.com"
ADMIN_PW = "testpass123"

PASS = 0
FAIL = 0

# One persistent loop for every async DB call — the AsyncSessionLocal engine binds
# to the first loop it runs on, so reusing arun() (new loop each time) would
# crash with "attached to a different loop".
LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(LOOP)


def arun(coro):
    return LOOP.run_until_complete(coro)


def ok(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        print(f"FAIL  {name}   {extra}")


# ── Seed ──────────────────────────────────────────────────────────
async def seed():
    url = (dotenv_values(".env") or {}).get("DATABASE_URL", "")
    if "localhost" not in url and "127.0.0.1" not in url:
        raise SystemExit("REFUSING: DATABASE_URL is not localhost.")
    async with AsyncSessionLocal() as s:
        # Clear prior test rows.
        did_rows = (await s.exec(select(Dealership.id).where(
            Dealership.dealership_name.in_(["Phase2 Test Lot A", "Phase2 Test Lot B"])))).all()
        for did in did_rows:
            # DealershipInventory first — its last_import_id FKs inventory_imports.
            # DealershipActivityEvent references users → clear before deleting users.
            for model in (DealershipInventory, InventoryImport, DealershipPriceLabelRule,
                          InventoryCsvMapping, DealershipActivityEvent):
                await s.exec(delete(model).where(model.dealership_id == did))
        await s.exec(delete(User).where(User.email.in_([MGR_A, MGR_B, REP_A])))
        for did in did_rows:
            await s.exec(delete(Dealership).where(Dealership.id == did))
        await s.commit()

        now = datetime.utcnow()
        da = Dealership(dealer_group="Phase2", dealership_name="Phase2 Test Lot A",
                        practice_addon_status="active",
                        practice_addon_current_period_end=now + timedelta(days=30),
                        created_at=now)
        db = Dealership(dealer_group="Phase2", dealership_name="Phase2 Test Lot B", created_at=now)
        s.add(da); s.add(db)
        await s.commit(); await s.refresh(da); await s.refresh(db)

        def mk(email, role, did):
            return User(email=email, full_name=email, first_name="P2", last_name="Test",
                        hashed_password=hash_password(PW), is_active=True, is_verified=True,
                        role=role, dealership_id=did, dealership_url=DOMAIN,
                        subscription_status="active",
                        purchased_plan="dealership" if role == "manager" else None,
                        created_at=now, updated_at=now)
        s.add(mk(MGR_A, "manager", da.id))
        s.add(mk(MGR_B, "manager", db.id))
        s.add(mk(REP_A, "salesperson", da.id))
        await s.commit()
        return da.id, db.id


def login(email, pw):
    r = requests.post(f"{BASE}/auth/login", data={"username": email, "password": pw}, timeout=15)
    r.raise_for_status()
    return r.json()["access_token"]


def H(tok):
    return {"Authorization": f"Bearer {tok}"}


# ── Vehicle builders ──────────────────────────────────────────────
# Distinct valid-looking VINs (17 chars, no I/O/Q).
VINS = [f"5XYP5DGC9PG0{i:05d}" for i in range(1, 11)]


def veh(i, condition):
    adv = 30000 - i * 100  # advertised "Our Price"
    return {
        "vin": VINS[i - 1], "stock_number": f"K{i:04d}", "condition": condition,
        "year": 2026, "make": "Kia", "model": "Sportage", "trim": "LX",
        "price": adv, "mileage": 5 if condition == "new" else 12000 + i,
        "listing_url": f"https://{DOMAIN}/vehicle/{VINS[i-1]}",
        "carfax_url": f"https://carfax.com/ar20/tok{i}",
        "photo_urls": [f"https://{DOMAIN}/p/{i}-1.jpg"],
        "price_lines": [
            {"label": "MSRP", "amount": 32000},
            {"label": "JBA Savings", "amount": -(2000 + i)},
            {"label": "Our Price", "amount": adv},
            {"label": "Military Offer", "amount": -500},
        ],
    }


def run_import(tok, veh_idxs, complete, dealership_path=None):
    """Create → vehicles → finish. Returns the finish summary."""
    base = f"{BASE}/dealership/inventory" if not dealership_path else dealership_path
    r = requests.post(f"{base}/imports", json={"source": "full_scan"}, headers=H(tok), timeout=15)
    r.raise_for_status()
    iid = r.json()["import_id"]
    vehicles = [veh(i, "new" if i % 2 else "used") for i in veh_idxs]
    r = requests.post(f"{base}/imports/{iid}/vehicles",
                      json={"vehicles": vehicles, "page_url": f"https://{DOMAIN}/inventory"},
                      headers=H(tok), timeout=30)
    r.raise_for_status()
    r = requests.post(f"{base}/imports/{iid}/finish", json={"complete": complete},
                      headers=H(tok), timeout=30)
    r.raise_for_status()
    out = r.json(); out["import_id"] = iid
    return out


async def set_car_sold_old(dealership_id, vin, days_ago):
    async with AsyncSessionLocal() as s:
        row = (await s.exec(select(DealershipInventory).where(
            DealershipInventory.dealership_id == dealership_id,
            DealershipInventory.vin == vin))).first()
        row.status = "sold"
        row.sold_at = datetime.utcnow() - timedelta(days=days_ago)
        row.sold_reason = "manual"
        s.add(row)
        await s.commit()
        return row.id


async def set_body_class(dealership_id, vins, bc):
    async with AsyncSessionLocal() as s:
        for v in vins:
            row = (await s.exec(select(DealershipInventory).where(
                DealershipInventory.dealership_id == dealership_id,
                DealershipInventory.vin == v))).first()
            if row:
                row.body_class = bc
                s.add(row)
        await s.commit()


def main():
    da, db = arun(seed())
    print(f"seeded dealership A={da} B={db}")
    mgrA = login(MGR_A, PW)
    mgrB = login(MGR_B, PW)
    repA = login(REP_A, PW)
    admin = login(ADMIN_EMAIL, ADMIN_PW)
    admin_path = f"{BASE}/admin/dealerships/{da}/inventory"

    # ── rep 403 on writes ────────────────────────────────────────
    print("\n== rep 403 on writes ==")
    r = requests.post(f"{BASE}/dealership/inventory/imports", json={"source": "full_scan"},
                      headers=H(repA), timeout=15)
    ok("rep create import → 403", r.status_code == 403, r.status_code)
    r = requests.post(f"{BASE}/dealership/inventory/sync",
                      json={"source_page_url": f"https://{DOMAIN}/inventory", "vehicles": []},
                      headers=H(repA), timeout=15)
    ok("rep /sync → 403", r.status_code == 403, r.status_code)
    # rep can still READ
    r = requests.get(f"{BASE}/dealership/inventory", headers=H(repA), timeout=15)
    ok("rep read inventory → 200", r.status_code == 200, r.status_code)

    # ── full import #1 (8 cars, complete) ────────────────────────
    print("\n== full import #1 (8 cars) ==")
    s1 = run_import(mgrA, list(range(1, 9)), complete=True)
    ok("import1 created 8", s1["counts"]["created"] == 8, s1["counts"])
    ok("import1 no missing first scan → applied", s1["status"] == "applied", s1["status"])

    # ── price labels approval ────────────────────────────────────
    print("\n== price labels ==")
    r = requests.get(f"{BASE}/dealership/inventory/price-labels", headers=H(mgrA), timeout=15)
    pl = r.json()
    ok("labels seen include unknown", pl["has_unknown"] is True)
    ok("not approved yet", pl["pricing_approved"] is False)
    labels = []
    for cond in ("new", "used"):
        labels += [
            {"condition": cond, "normalized_label": "msrp", "kind": "msrp", "is_advertised": False},
            {"condition": cond, "normalized_label": "jba savings", "kind": "discount", "is_advertised": False},
            {"condition": cond, "normalized_label": "our price", "kind": "final", "is_advertised": True},
            {"condition": cond, "normalized_label": "military offer", "kind": "conditional", "is_advertised": False},
        ]
    r = requests.put(f"{BASE}/dealership/inventory/price-labels", json={"labels": labels},
                     headers=H(mgrA), timeout=20)
    ok("put labels ok", r.status_code == 200 and r.json()["pricing_approved"] is True, r.text[:200])
    # a car now reflects advertised price + msrp + conditional-not-subtracted
    r = requests.get(f"{BASE}/dealership/inventory?q={VINS[0]}", headers=H(mgrA), timeout=15)
    car = r.json()["items"][0]
    ok("car price = advertised 'Our Price' (29900)", car["price"] == 29900, car["price"])
    ok("car msrp = 32000", car["msrp"] == 32000, car.get("msrp"))
    ok("price_lines present on read", len(car.get("price_lines", [])) == 4, car.get("price_lines"))
    kinds = [l["kind"] for l in car["price_lines"]]
    ok("conditional kind on military line", "conditional" in kinds, kinds)

    # ── reject multiple advertised per condition ─────────────────
    bad = [{"condition": "new", "normalized_label": "msrp", "kind": "msrp", "is_advertised": True},
           {"condition": "new", "normalized_label": "our price", "kind": "final", "is_advertised": True}]
    r = requests.put(f"{BASE}/dealership/inventory/price-labels", json={"labels": bad},
                     headers=H(mgrA), timeout=15)
    ok("two advertised per condition → 422", r.status_code == 422, r.status_code)

    # ── scan #2 → awaiting_confirmation (6 of 8 = 75%) → confirm yes
    print("\n== scan #2 → sold confirm (yes) ==")
    s2 = run_import(mgrA, list(range(1, 7)), complete=True)
    ok("scan2 awaiting_confirmation", s2["status"] == "awaiting_confirmation", s2["status"])
    ok("scan2 missing == 2", s2["counts"]["missing"] == 2, s2["counts"])
    ok("scan2 lists missing cars", len(s2["missing_cars"]) == 2, s2["missing_cars"])
    r = requests.post(f"{BASE}/dealership/inventory/imports/{s2['import_id']}/confirm-sold",
                      json={"mark_sold": True}, headers=H(mgrA), timeout=15)
    ok("confirm-sold marked 2", r.json().get("marked_sold") == 2, r.text[:200])

    # ── scan #3 → sanity block (2 of 6 active = 33% < 70%) ───────
    print("\n== scan #3 → sanity block ==")
    s3 = run_import(mgrA, list(range(1, 3)), complete=True)
    ok("scan3 blocked_sanity", s3["status"] == "blocked_sanity", s3["status"])
    ok("scan3 warn text", "far fewer cars" in s3["summary_text"], s3["summary_text"])
    # nothing newly sold
    r = requests.get(f"{BASE}/dealership/inventory?status=sold&limit=100", headers=H(mgrA), timeout=15)
    ok("still only 2 sold after sanity block", r.json()["total"] == 2, r.json()["total"])

    # ── reactivation: scan #4 with all 8 → the 2 sold come back ──
    print("\n== scan #4 → reactivation ==")
    s4 = run_import(mgrA, list(range(1, 9)), complete=True)
    ok("scan4 reactivated 2", s4["counts"]["reactivated"] == 2, s4["counts"])
    ok("scan4 applied (no missing)", s4["status"] == "applied", s4["status"])
    r = requests.get(f"{BASE}/dealership/inventory?status=sold&limit=100", headers=H(mgrA), timeout=15)
    ok("0 sold after reactivation", r.json()["total"] == 0, r.json()["total"])

    # ── incomplete never marks sold ─────────────────────────────
    print("\n== incomplete never sold ==")
    s5 = run_import(mgrA, list(range(1, 3)), complete=False)
    ok("incomplete → applied", s5["status"] == "applied", s5["status"])
    r = requests.get(f"{BASE}/dealership/inventory?status=sold&limit=100", headers=H(mgrA), timeout=15)
    ok("incomplete scan marked nothing sold", r.json()["total"] == 0, r.json()["total"])

    # ── visibility: recent vs old sold ──────────────────────────
    print("\n== sold visibility ==")
    s6 = run_import(mgrA, list(range(1, 8)), complete=True)  # 7 of 8 = 87.5% → missing 1
    requests.post(f"{BASE}/dealership/inventory/imports/{s6['import_id']}/confirm-sold",
                  json={"mark_sold": True}, headers=H(mgrA), timeout=15)
    recent_vin = VINS[7]  # car #8 was the missing one
    r = requests.get(f"{BASE}/dealership/inventory?limit=100", headers=H(mgrA), timeout=15)
    default_vins = {it["vin"] for it in r.json()["items"]}
    ok("recent sold visible in default list", recent_vin in default_vins, recent_vin)
    r = requests.get(f"{BASE}/dealership/inventory?status=active&limit=100", headers=H(mgrA), timeout=15)
    ok("recent sold absent from status=active", recent_vin not in {it["vin"] for it in r.json()["items"]})
    ok("inventory_updated_at present", r.json().get("inventory_updated_at") is not None)
    # make it OLD (>60d) and confirm default hides it but exact VIN shows it
    arun(set_car_sold_old(da, recent_vin, 90))
    r = requests.get(f"{BASE}/dealership/inventory?limit=100", headers=H(mgrA), timeout=15)
    ok("old sold hidden from default list", recent_vin not in {it["vin"] for it in r.json()["items"]})
    r = requests.get(f"{BASE}/dealership/inventory?q={recent_vin}", headers=H(mgrA), timeout=15)
    ok("old sold found by exact VIN", recent_vin in {it["vin"] for it in r.json()["items"]})

    # ── practice rejects a sold car ─────────────────────────────
    print("\n== practice sold exclusion ==")
    # get the sold car's id
    r = requests.get(f"{BASE}/dealership/inventory?q={recent_vin}", headers=H(mgrA), timeout=15)
    sold_id = r.json()["items"][0]["id"]
    r = requests.post(f"{BASE}/practice/sessions",
                      json={"inventory_id": sold_id, "scenario": "monthly_payment", "difficulty": "easy"},
                      headers=H(mgrA), timeout=20)
    body = r.text
    ok("practice on sold car → 422 CAR_SOLD", r.status_code == 422 and "CAR_SOLD" in body, f"{r.status_code} {body[:150]}")

    # ── alternatives exclude sold (direct service check, deterministic) ──
    print("\n== alternatives exclude sold ==")
    arun(set_body_class(da, VINS[:4], "SUV"))

    async def alt_check():
        async with AsyncSessionLocal() as s:
            src = (await s.exec(select(DealershipInventory).where(
                DealershipInventory.dealership_id == da,
                DealershipInventory.vin == VINS[0]))).first()
            alts = await imp_find_alternatives(s, src)
            return {a["vin"] for a in alts}
    from app.services.alternatives import find_alternatives as imp_find_alternatives
    alt_vins = arun(alt_check())
    ok("sold car excluded from alternatives", recent_vin not in alt_vins, alt_vins)

    # ── manager of another dealership → 404 on A's import ────────
    print("\n== cross-dealership 404 ==")
    r = requests.post(f"{BASE}/dealership/inventory/imports/{s6['import_id']}/finish",
                      json={"complete": True}, headers=H(mgrB), timeout=15)
    ok("mgrB finishing A's import → 404", r.status_code == 404, r.status_code)

    # ── admin with dealership_id ─────────────────────────────────
    print("\n== admin acts on dealership ==")
    r = requests.get(f"{admin_path}", headers=H(admin), timeout=15)
    ok("admin list A inventory → 200", r.status_code == 200, r.status_code)
    sa = run_import(admin, [1, 2, 3], complete=False, dealership_path=admin_path)
    ok("admin import on A → applied", sa["status"] == "applied", sa["status"])
    # sticker (admin only)
    r = requests.put(f"{BASE}/admin/dealerships/{da}/window-sticker",
                     json={"template": "http://x/{vin}", "condition": "new"}, headers=H(admin), timeout=15)
    ok("sticker http → 422", r.status_code == 422, r.status_code)
    r = requests.put(f"{BASE}/admin/dealerships/{da}/window-sticker",
                     json={"template": "https://x.com/sticker?vin=NOVIN", "condition": "new"},
                     headers=H(admin), timeout=15)
    ok("sticker no {vin} → 422", r.status_code == 422, r.status_code)
    r = requests.put(f"{BASE}/admin/dealerships/{da}/window-sticker",
                     json={"template": "https://x.com/sticker?vin={vin}", "condition": "new"},
                     headers=H(admin), timeout=15)
    ok("sticker valid → 200", r.status_code == 200, r.text[:150])
    # a NEW car gets the filled URL; a USED car does not
    r = requests.get(f"{BASE}/dealership/inventory?q={VINS[0]}", headers=H(mgrA), timeout=15)
    new_car = r.json()["items"][0]  # VINS[0] = car #1 = new
    ok("new car window_sticker_url filled", new_car.get("window_sticker_url") and VINS[0] in new_car["window_sticker_url"],
       new_car.get("window_sticker_url"))
    r = requests.get(f"{BASE}/dealership/inventory?q={VINS[1]}", headers=H(mgrA), timeout=15)
    used_car = r.json()["items"][0]  # VINS[1] = car #2 = used
    ok("used car window_sticker_url null (new-only sticker)", used_car.get("window_sticker_url") is None,
       used_car.get("window_sticker_url"))

    # ── CSV round trip ───────────────────────────────────────────
    print("\n== CSV preview → mapping → import ==")
    csv_text = ("Stock #,VIN #,Yr,Make,Model,Trim,New/Used,MSRP,Internet Price,Photo URLs\n"
                "C9001,5XYP5DGC9PG090001,2025,Kia,Telluride,SX,Used,45000,42500,https://x/a.jpg|https://x/b.jpg\n"
                "C9002,5XYP5DGC9PG090002,2026,Kia,K5,GT,New,34000,31999,https://x/c.jpg\n")
    files = {"file": ("inv.csv", io.BytesIO(csv_text.encode()), "text/csv")}
    r = requests.post(f"{BASE}/dealership/inventory/csv/preview", files=files, headers=H(mgrA), timeout=20)
    prev = r.json()
    ok("csv preview headers", "VIN #" in prev["headers"], prev.get("headers"))
    ok("csv automap vin", prev["mapping"]["fields"].get("vin") == "VIN #", prev["mapping"]["fields"])
    ok("csv automap price lines", len(prev["mapping"]["price_lines"]) == 2, prev["mapping"]["price_lines"])
    r = requests.put(f"{BASE}/dealership/inventory/csv/mapping",
                     json={"mapping": prev["mapping"]}, headers=H(mgrA), timeout=15)
    ok("csv save mapping", r.status_code == 200, r.status_code)
    files = {"file": ("inv.csv", io.BytesIO(csv_text.encode()), "text/csv")}
    r = requests.post(f"{BASE}/dealership/inventory/csv/import", files=files, headers=H(mgrA), timeout=30)
    imp_res = r.json()
    ok("csv import created 2", imp_res["counts"]["created"] == 2, imp_res.get("counts"))
    r = requests.get(f"{BASE}/dealership/inventory?q=5XYP5DGC9PG090001", headers=H(mgrA), timeout=15)
    csv_car = r.json()["items"][0]
    ok("csv car price = internet (final)", csv_car["price"] == 42500, csv_car["price"])

    print(f"\n{PASS} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
