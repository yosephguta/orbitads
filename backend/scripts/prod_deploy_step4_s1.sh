#!/usr/bin/env bash
# Prod deploy for DealersOrbit — step 4, Session 1 (share-page IP fix + practice
# schema + Stripe Practice add-on + entitlement).
# Run from EC2: ssh -i ~/.ssh/orbitads-key.pem ubuntu@50.19.170.160
#
# BEFORE running this script (in order):
#   1. From the Mac, push the step-4 S1 commit to origin/master:
#        cd ~/Desktop/dealersorbit/orbitads && git push origin master
#   2. On EC2, pull it:
#        cd ~/orbitads && git pull origin master
#   3. No pip install needed — step 4 S1 adds NO new dependencies (stripe/asyncpg/
#      slowapi already installed; ipaddress is stdlib).
#   4. (Optional, for the Practice add-on to be buyable) add the LIVE price to .env:
#        echo 'STRIPE_PRICE_PRACTICE=price_xxx' >> ~/orbitads/backend/.env
#      SAFE to deploy WITHOUT it: the config default is '' and the checkout endpoint
#      returns 503 until it's set. Nothing else depends on it.
#
# Then run this script:
#   chmod +x scripts/prod_deploy_step4_s1.sh
#   bash scripts/prod_deploy_step4_s1.sh --dry-run   # preview, change nothing
#   bash scripts/prod_deploy_step4_s1.sh             # migrate + restart + checks
#
# What it does, in order:
#   1. migrate_step4_practice  (appointment_preps, practice_sessions, practice_turns,
#      dealership_activity_events + dealerships add-on columns)  [dry → real]
#   2. restart_and_check.sh    (check_schema → restart orbitads → poll /health)
#   3. smoke test: GET /v/doesnotexist → 404 (share page still live after the IP fix)

set -euo pipefail

PYTHON=/home/ubuntu/orbitads/venv/bin/python
BACKEND_DIR=/home/ubuntu/orbitads/backend

DRY_RUN=false
if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=true
fi

echo "=============================="
echo " DealersOrbit step-4 S1 deploy"
echo " dry_run=$DRY_RUN"
echo "=============================="
echo ""

cd "$BACKEND_DIR"

# ── Step 1: practice/prep/activity schema + dealership add-on columns ────────
echo ">> Step 1: migrate_step4_practice"
if $DRY_RUN; then
  $PYTHON -m scripts.migrate_step4_practice --dry-run
else
  $PYTHON -m scripts.migrate_step4_practice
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

# ── Step 3: smoke test — share page still serves (IP fix is additive) ────────
echo ">> Step 3: smoke test GET /v/doesnotexist (expect 404 + 'Link not found')"
SMOKE_CODE=$(curl -s -o /tmp/_s4_smoke.html -w "%{http_code}" https://api.dealersorbit.com/v/doesnotexist || echo "FAIL")
echo "   HTTP $SMOKE_CODE"
if [[ "$SMOKE_CODE" == "404" ]] && grep -qi "Link not found" /tmp/_s4_smoke.html; then
  echo "   OK — share page is live."
else
  echo "   WARNING — expected 404 + 'Link not found'. Inspect /tmp/_s4_smoke.html and the logs."
fi
rm -f /tmp/_s4_smoke.html
echo ""

echo "=============================="
echo " Deploy complete."
echo ""
echo " Verify:"
echo "   # new tables exist (psql into RDS):"
echo "   #   \\d practice_sessions   \\d practice_turns   \\d appointment_preps   \\d dealership_activity_events"
echo "   # dealership add-on columns:"
echo "   #   \\d dealerships   → practice_addon_status / _subscription_id / _current_period_end"
echo "   # /auth/me has the additive 'practice' object (use a real prod token):"
echo "   #   curl -s https://api.dealersorbit.com/api/v1/auth/me -H 'Authorization: Bearer <token>' | python3 -m json.tool | grep -A6 '\"practice\"'"
echo "=============================="
echo ""
echo "ROLLBACK (if needed):"
echo "  - Code: git revert the step-4 S1 commit, then bash scripts/restart_and_check.sh."
echo "  - Tables/columns: harmless to leave (unused if code reverted). To drop:"
echo "      DROP TABLE dealership_activity_events; DROP TABLE practice_turns;"
echo "      DROP TABLE practice_sessions; DROP TABLE appointment_preps;"
echo "      ALTER TABLE dealerships DROP COLUMN practice_addon_status,"
echo "        DROP COLUMN practice_addon_subscription_id,"
echo "        DROP COLUMN practice_addon_current_period_end;"
