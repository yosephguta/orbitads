"""
Phase 2 (S2) one-off: add the full-inventory-scan fields to the JBA dealer config.

Adds, under config_json.inventory:
  - pagination   — how the "Scan whole inventory" walker moves between pages
  - price_lines  — how to read every {label, amount} line off a card (dl.pricing-detail)
  - scan_paths   — the new + used inventory start paths to walk
and, under config_json.inventory.fields:
  - carfax       — the per-car Carfax link on the card (captured, never generated)

Idempotent: a deep merge that only sets these keys (existing config is preserved).
Dry-run by default; pass --apply to write. Works against whatever DATABASE_URL is
in .env, so it runs on dev now and on prod at S4 (same script).

Nothing here is JBA-specific in the extension CODE — the selectors live only in the
dealer config (this row). Other dealers get their own config values.

Usage:
    python scripts/update_jba_inventory_config.py            # dry-run (prints the diff)
    python scripts/update_jba_inventory_config.py --apply    # write it
    python scripts/update_jba_inventory_config.py --domain jbakia.com --apply
"""
import asyncio
import argparse
import json
import os

import asyncpg
from dotenv import load_dotenv

load_dotenv()

DEFAULT_DOMAIN = "jbakia.com"

# ── The config fragment to merge into config_json.inventory ───────────────────
# Pagination CONFIRMED from the saved JBA card-grid HTML (reports/samples/phase2-s2/):
# dealer.com (DDC) uses an offset URL param `start` with page_size 20 (page 1 = no
# param). The server also renders a <link rel="next" href="...?start=20"> in the
# <head> on every page except the last — that is the robust, self-terminating
# next-page signal the scan follows (present even before the cards hydrate). The
# visible paging widget + results-count are client-rendered (not in the server
# HTML), so the scan reads the lot total from the embedded pageInfo JSON for the
# "page X of Y" label only.
INVENTORY_PATCH = {
    "pagination": {
        "mode": "url_param",             # fallback walker: start=0, 20, 40, …
        "param": "start",
        "page_size": 20,
        # Primary driver: the server-rendered head link (absent on the last page).
        "next_selector": "link[rel='next']",
        # No DOM results-count on JBA; the extractor falls back to the pageInfo JSON.
        "total_count_selector": None,
    },
    "price_lines": {
        "container": "dl.pricing-detail",
        "label_selector": "span.price-label",
        "value_selector": "span.price-value",
        "skip_selector": "dd.pricing-divider",
    },
    "scan_paths": [
        {"condition": "new",  "path": "/new-inventory/index.htm"},
        {"condition": "used", "path": "/used-inventory/index.htm"},
    ],
}

# Merged into config_json.inventory.fields:
FIELDS_PATCH = {
    "carfax": "a.carfax[href*='carfax.com/vehiclehistory/'], a[href*='carfax.com/vehiclehistory/']",
}


async def main(domain: str, apply: bool) -> None:
    dsn = os.getenv("DATABASE_URL", "").replace("+asyncpg", "")
    if not dsn:
        raise SystemExit("DATABASE_URL not set")
    conn = await asyncpg.connect(dsn)
    try:
        # Resolve the platform id via the domain mapping, then fall back to source_url.
        pid = await conn.fetchval(
            "SELECT platform_id FROM dealer_platform_domains WHERE domain = $1", domain
        )
        if pid is None:
            pid = await conn.fetchval(
                "SELECT platform_id FROM dealer_platform_domains WHERE domain = $1",
                "www." + domain,
            )
        if pid is None:
            row = await conn.fetchval(
                "SELECT id FROM dealer_platforms WHERE source_url ILIKE $1 AND status = 'active' "
                "ORDER BY id DESC LIMIT 1",
                f"%{domain}%",
            )
            pid = row
        if pid is None:
            raise SystemExit(f"No dealer_platform found for domain {domain!r}")

        raw = await conn.fetchval("SELECT config_json FROM dealer_platforms WHERE id = $1", pid)
        if raw is None:
            raise SystemExit(f"Platform {pid} has no config_json")
        cfg = raw if isinstance(raw, dict) else json.loads(raw)

        inv = cfg.setdefault("inventory", {})
        fields = inv.setdefault("fields", {})

        before = json.dumps(cfg, indent=2, sort_keys=True)

        # Deep-merge our keys (do not disturb anything else).
        for k, v in INVENTORY_PATCH.items():
            inv[k] = v
        for k, v in FIELDS_PATCH.items():
            fields[k] = v

        after = json.dumps(cfg, indent=2, sort_keys=True)

        print(f"Platform id={pid} (domain {domain})")
        print("── inventory.pagination ──")
        print(json.dumps(inv.get("pagination"), indent=2))
        print("── inventory.price_lines ──")
        print(json.dumps(inv.get("price_lines"), indent=2))
        print("── inventory.scan_paths ──")
        print(json.dumps(inv.get("scan_paths"), indent=2))
        print("── inventory.fields.carfax ──")
        print(json.dumps(fields.get("carfax"), indent=2))

        if before == after:
            print("\nNo change (already applied).")
            return
        if not apply:
            print("\nDRY-RUN — pass --apply to write. (config_json is stored as a string column)")
            return

        # config_json is a Postgres `json` column — cast the JSON string on write.
        await conn.execute(
            "UPDATE dealer_platforms SET config_json = $1::json WHERE id = $2",
            json.dumps(cfg),
            pid,
        )
        print("\nAPPLIED.")
    finally:
        await conn.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--domain", default=DEFAULT_DOMAIN)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    asyncio.run(main(args.domain, args.apply))
