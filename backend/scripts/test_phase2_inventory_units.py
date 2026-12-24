"""
Phase 2 — Session 1 unit tests for the inventory import service (pure functions,
no DB). Run from orbitads/backend:

    /usr/bin/python3 -m scripts.test_phase2_inventory_units

Covers (per the S1 TEST gate):
  * label mapping
  * `price` is NEVER computed by subtraction (reads the advertised line)
  * conditional lines never change `price` or `msrp`
  * an unknown label → kind 'unknown' + had_unknown flag
  * pricing not approved → price keeps the submitted card price
  * CSV auto-mapping on messy headers
  * apply_csv_mapping builds a vehicle dict with price lines + final price
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.models.price_label_rule import DealershipPriceLabelRule as Rule  # noqa: E402
from app.services import inventory_import as imp  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        print(f"FAIL  {name}  {extra}")


def _rule(cond, label, kind, advertised=False):
    return Rule(dealership_id=1, condition=cond, normalized_label=imp.normalize_label(label),
                display_label=label, kind=kind, is_advertised=advertised)


def rules_for(*rules):
    out = {}
    for r in rules:
        out.setdefault(r.condition, {})[r.normalized_label] = r
    return out


# ── 1. Label mapping (new JBA card) ───────────────────────────────
def test_label_mapping():
    rbc = rules_for(
        _rule("new", "MSRP", "msrp"),
        _rule("new", "JBA Savings", "discount"),
        _rule("new", "Dealer Processing Charge", "fee"),
        _rule("new", "JBA Price Freight and Destination Included", "final", advertised=True),
    )
    lines = [
        {"label": "MSRP", "amount": 23725, "kind": None},
        {"label": "JBA Savings", "amount": -901, "kind": None},
        {"label": "Dealer Processing Charge (not required by law)", "amount": 800, "kind": None},
        {"label": "JBA Price Freight and Destination Included", "amount": 23624, "kind": None},
    ]
    mapped, price, msrp, unk = imp.map_price_lines("new", lines, rbc, True, 23624)
    kinds = [m["kind"] for m in mapped]
    check("kinds assigned from rules", kinds == ["msrp", "discount", "fee", "final"], kinds)
    check("msrp extracted", msrp == 23725, msrp)
    check("advertised price = final line", price == 23624, price)
    check("no unknown labels", unk is False, unk)


# ── 2. price is NEVER computed by subtraction ─────────────────────
def test_no_subtraction():
    # Advertised line (30000) deliberately != msrp(32000) - discount(5000) = 27000.
    rbc = rules_for(
        _rule("used", "Retail Value", "msrp"),
        _rule("used", "Big Savings", "discount"),
        _rule("used", "Our Price", "final", advertised=True),
    )
    lines = [
        {"label": "Retail Value", "amount": 32000, "kind": None},
        {"label": "Big Savings", "amount": -5000, "kind": None},
        {"label": "Our Price", "amount": 30000, "kind": None},
    ]
    mapped, price, msrp, unk = imp.map_price_lines("used", lines, rbc, True, 30000)
    check("price reads the advertised line, not msrp-discount", price == 30000, price)
    check("price != subtraction result (27000)", price != 27000, price)
    check("msrp = retail value line", msrp == 32000, msrp)


# ── 3. conditional lines never reduce price or msrp ───────────────
def test_conditional_never_reduces():
    rbc = rules_for(
        _rule("new", "MSRP", "msrp"),
        _rule("new", "Our Price", "final", advertised=True),
        _rule("new", "Military Offer", "conditional"),
        _rule("new", "College Grad", "conditional"),
    )
    lines = [
        {"label": "MSRP", "amount": 40000, "kind": None},
        {"label": "Our Price", "amount": 38000, "kind": None},
        {"label": "Military Offer", "amount": -500, "kind": None},
        {"label": "College Grad", "amount": -400, "kind": None},
    ]
    mapped, price, msrp, unk = imp.map_price_lines("new", lines, rbc, True, 38000)
    check("conditional lines present but price unchanged", price == 38000, price)
    check("conditional did not touch msrp", msrp == 40000, msrp)
    check("conditional kinds preserved",
          [m["kind"] for m in mapped] == ["msrp", "final", "conditional", "conditional"],
          [m["kind"] for m in mapped])


# ── 4. unknown label → 'unknown' + flag ───────────────────────────
def test_unknown_label():
    rbc = rules_for(_rule("new", "MSRP", "msrp"), _rule("new", "Our Price", "final", advertised=True))
    lines = [
        {"label": "MSRP", "amount": 30000, "kind": None},
        {"label": "Mystery Rebate", "amount": -1000, "kind": None},  # no rule
        {"label": "Our Price", "amount": 29000, "kind": None},
    ]
    mapped, price, msrp, unk = imp.map_price_lines("new", lines, rbc, True, 29000)
    check("unknown label flagged", unk is True)
    check("unknown line kind == unknown", mapped[1]["kind"] == "unknown", mapped[1])
    check("unknown never guessed as discount", price == 29000, price)


# ── 5. pricing not approved → keep submitted card price ───────────
def test_not_approved_keeps_submitted():
    rbc = rules_for(_rule("new", "Our Price", "final", advertised=True))
    lines = [{"label": "Our Price", "amount": 25000, "kind": None}]
    mapped, price, msrp, unk = imp.map_price_lines("new", lines, rbc, False, 24999)
    check("not approved → price = submitted card price", price == 24999, price)


# ── 6. CSV auto-mapping on messy headers ──────────────────────────
def test_csv_automap():
    headers = ["Stock #", "VIN #", "Yr", "Make", "Model", "Trim Level",
               "Odometer", "Ext. Color", "Interior", "New/Used",
               "MSRP", "JBA Savings", "Internet Price", "Photo URLs", "CARFAX Link", "VDP URL"]
    m = imp.guess_csv_mapping(headers)
    f = m["fields"]
    check("vin header mapped", f.get("vin") == "VIN #", f.get("vin"))
    check("stock mapped", f.get("stock_number") == "Stock #", f.get("stock_number"))
    check("year mapped", f.get("year") == "Yr", f.get("year"))
    check("mileage mapped", f.get("mileage") == "Odometer", f.get("mileage"))
    check("condition mapped", f.get("condition") == "New/Used", f.get("condition"))
    check("carfax mapped", f.get("carfax_url") == "CARFAX Link", f.get("carfax_url"))
    check("listing url mapped", f.get("listing_url") == "VDP URL", f.get("listing_url"))
    check("photos mapped", f.get("photo_urls") == "Photo URLs", f.get("photo_urls"))
    pl_headers = {p["header"] for p in m["price_lines"]}
    check("every price column became a price line",
          pl_headers == {"MSRP", "JBA Savings", "Internet Price"}, pl_headers)
    kinds = {p["header"]: p["kind"] for p in m["price_lines"]}
    check("MSRP kind guessed", kinds.get("MSRP") == "msrp", kinds)
    check("savings kind guessed", kinds.get("JBA Savings") == "discount", kinds)
    check("internet price kind guessed final", kinds.get("Internet Price") == "final", kinds)
    # price columns must NOT be swallowed by the 'color' field hint
    check("color field not stealing a price col", f.get("exterior_color") == "Ext. Color", f.get("exterior_color"))


# ── 7. apply_csv_mapping builds a vehicle dict ────────────────────
def test_apply_csv_mapping():
    headers = ["VIN #", "Stock #", "MSRP", "Internet Price", "Photo URLs"]
    m = imp.guess_csv_mapping(headers)
    record = {
        "VIN #": "5XYP5DGC9PG123456", "Stock #": "K1234",
        "MSRP": "$32,000", "Internet Price": "$29,500",
        "Photo URLs": "https://a/1.jpg|https://a/2.jpg https://a/3.jpg",
    }
    v = imp.apply_csv_mapping(record, m)
    check("vin passed through", v.get("vin") == "5XYP5DGC9PG123456", v.get("vin"))
    check("price = internet (final) price", v.get("price") == 29500, v.get("price"))
    check("photos split on | and whitespace", v.get("photo_urls") == [
        "https://a/1.jpg", "https://a/2.jpg", "https://a/3.jpg"], v.get("photo_urls"))
    labels = {ln["label"] for ln in v["price_lines"]}
    check("price lines carried", labels == {"MSRP", "Internet Price"}, labels)


def main():
    for fn in [test_label_mapping, test_no_subtraction, test_conditional_never_reduces,
               test_unknown_label, test_not_approved_keeps_submitted, test_csv_automap,
               test_apply_csv_mapping]:
        print(f"\n== {fn.__name__} ==")
        fn()
    print(f"\n{PASS} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
