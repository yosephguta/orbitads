#!/usr/bin/env bash
# Prod deploy for DealersOrbit — Phase 2 inventory groundwork.
#
# Session 1 (backend) adds:
#   - dealership_inventory: status active|sold (+ migrate legacy 'removed'→'sold'),
#     sold_at, sold_reason, msrp, price_lines_json, raw_json, last_import_id
#   - dealerships: inventory_updated_at, window_sticker_url_template,
#     window_sticker_condition, pricing_approved
#   - new tables: inventory_imports, dealership_price_label_rules,
#     inventory_csv_mappings
#   - one import service + import/CSV/price-label/sticker endpoints; /sync is now
#     manager/admin-only and a thin wrapper over the import service
#
# ⚠️  This script runs at the S4 release. The S2 + S4 one-offs are now wired in
#     below (each respects --dry-run), IN ORDER, all BEFORE the restart:
#       - S1: migrate_phase2_inventory       (columns + 3 tables + removed→sold)
#       - S4: migrate_s4_jobs_inventory      (jobs.inventory_id — make-a-video link)
#       - S2: update_jba_inventory_config    (JBA pagination + card price-line/carfax)
#     Re-run the "Before any push" audit at S4 and list every migration/one-off.
#
# Run from EC2: ssh -i ~/.ssh/orbitads-key.pem ubuntu@50.19.170.160
#
# BEFORE running this script (in order):
#   1. From the Mac, push master (carries ALL unpushed phase-2 commits):
#        cd ~/Desktop/dealersorbit/orbitads && git push origin master
#   2. On EC2, pull:
#        cd ~/orbitads && git pull origin master
#   3. No new Python deps in S1 (csv is stdlib; asyncpg already installed).
#
# Then:
#   chmod +x scripts/prod_deploy_phase2.sh
#   bash scripts/prod_deploy_phase2.sh --dry-run   # preview, change nothing
#   bash scripts/prod_deploy_phase2.sh             # migrate + restart + checks
#
# What it does, in order:
#   1. migrate_phase2_inventory  (columns + 3 tables + removed→sold) [dry → real]
#   2. restart_and_check.sh      (check_schema → restart orbitads → poll /health)
#   3. smoke tests

set -euo pipefail

PYTHON=/home/ubuntu/orbitads/venv/bin/python
BACKEND_DIR=/home/ubuntu/orbitads/backend

DRY_RUN=false
if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=true
fi

echo "=============================="
echo " DealersOrbit phase-2 deploy"
echo " dry_run=$DRY_RUN"
echo "=============================="
echo ""

cd "$BACKEND_DIR"

# ── Step 1: inventory schema migration (S1) ─────────────────────────────────
echo ">> Step 1: migrate_phase2_inventory (S1)"
if $DRY_RUN; then
  $PYTHON -m scripts.migrate_phase2_inventory --dry-run
else
  $PYTHON -m scripts.migrate_phase2_inventory
fi
echo ""

# ── Step 1b: jobs.inventory_id migration (S4) — after S1 (needs the FK target) ─
echo ">> Step 1b: migrate_s4_jobs_inventory (S4 — jobs.inventory_id)"
if $DRY_RUN; then
  $PYTHON -m scripts.migrate_s4_jobs_inventory --dry-run
else
  $PYTHON -m scripts.migrate_s4_jobs_inventory
fi
echo ""

# ── Step 1c: JBA dealer-config one-off (S2 — pagination + price-line/carfax) ──
echo ">> Step 1c: update_jba_inventory_config (S2)"
if $DRY_RUN; then
  $PYTHON -m scripts.update_jba_inventory_config         # dry-run default (prints diff)
else
  $PYTHON -m scripts.update_jba_inventory_config --apply
fi
echo ""

if $DRY_RUN; then
  echo "=============================="
  echo " Dry run complete. No changes made."
  echo " Re-run without --dry-run to apply."
  echo "=============================="
  exit 0
fi

# ── Step 2: Schema check + restart + health poll ────────────────────────────
echo ">> Step 2: Schema check + restart + health check..."
bash "$BACKEND_DIR/scripts/restart_and_check.sh"
echo ""

# ── Step 3: smoke tests ──────────────────────────────────────────────────────
echo ">> Step 3a: GET /health (expect 200)"
H=$(curl -s -o /dev/null -w "%{http_code}" https://api.dealersorbit.com/health || echo "FAIL")
echo "   HTTP $H"

echo ">> Step 3b: new route present — GET /api/v1/dealership/inventory/imports"
echo "   (expect 401/403 unauthenticated, NOT 404)"
R=$(curl -s -o /dev/null -w "%{http_code}" https://api.dealersorbit.com/api/v1/dealership/inventory/imports || echo "FAIL")
echo "   HTTP $R"
if [[ "$R" == "401" || "$R" == "403" ]]; then
  echo "   OK — route is live (auth-gated)."
else
  echo "   WARNING — expected 401/403. 404 means the route didn't deploy. Check logs."
fi
echo ""

echo ">> Step 3c: S4 route present — GET /api/v1/dealership/inventory/1/video-photos"
echo "   (expect 401/403 unauthenticated, NOT 404)"
V=$(curl -s -o /dev/null -w "%{http_code}" https://api.dealersorbit.com/api/v1/dealership/inventory/1/video-photos || echo "FAIL")
echo "   HTTP $V"
if [[ "$V" == "401" || "$V" == "403" ]]; then
  echo "   OK — make-a-video-from-inventory route is live (auth-gated)."
else
  echo "   WARNING — expected 401/403. 404 means the S4 route didn't deploy. Check logs."
fi
echo ""

echo "=============================="
echo " Deploy complete."
echo ""
echo " Verify (psql into RDS):"
echo "   \\d inventory_imports   \\d dealership_price_label_rules   \\d inventory_csv_mappings"
echo "   \\d dealership_inventory  → msrp/price_lines_json/raw_json/sold_at/sold_reason/last_import_id"
echo "   \\d dealerships           → inventory_updated_at/window_sticker_*/pricing_approved"
echo "   SELECT count(*) FROM dealership_inventory WHERE status='removed';  -- expect 0 (migrated)"
echo "=============================="
echo ""
echo "ROLLBACK (if needed):"
echo "  - Code: git revert the phase-2 commit(s), then bash scripts/restart_and_check.sh."
echo "  - Tables/columns: harmless to leave (unused if code reverted). The"
echo "    removed→sold data migration is NOT auto-reversible; to undo:"
echo "      UPDATE dealership_inventory SET status='removed' WHERE sold_reason='manual' AND <your filter>;"
echo "    (Only legacy 'removed' rows were touched; new 'sold' rows should stay sold.)"
