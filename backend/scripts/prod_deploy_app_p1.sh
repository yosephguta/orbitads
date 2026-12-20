#!/usr/bin/env bash
# Prod deploy for DealersOrbit — mobile app phase 1, Session 1 (backend).
#   - carried fixes (make casing, admin Videos Sent manager-exclusion by role)
#   - app refresh tokens (app_refresh_tokens) + /auth/refresh + /auth/logout + login client=app
#   - push devices (push_devices) + /devices/push-token + app/services/push.py + admin test-push
#   - app version tracking (users.last_app_version / last_app_platform)
#
# Run from EC2: ssh -i ~/.ssh/orbitads-key.pem ubuntu@50.19.170.160
#
# BEFORE running this script (in order):
#   1. From the Mac, push the app-p1-s1 commit to origin/master:
#        cd ~/Desktop/dealersorbit/orbitads && git push origin master
#   2. On EC2, pull it:
#        cd ~/orbitads && git pull origin master
#   3. No pip install needed — this session adds NO new dependencies
#      (httpx/asyncpg/slowapi already installed; hashlib/secrets are stdlib).
#   4. (Optional, enables push sending) add the Expo access token to .env — do this
#      in S3 once Expo is set up; SAFE to deploy WITHOUT it now (send_push logs +
#      skips, and the admin test-push endpoint reports "not configured"):
#        echo 'EXPO_ACCESS_TOKEN=xxxxxxxx' >> ~/orbitads/backend/.env
#      then re-run: bash scripts/restart_and_check.sh
#
# Then run this script:
#   chmod +x scripts/prod_deploy_app_p1.sh
#   bash scripts/prod_deploy_app_p1.sh --dry-run   # preview, change nothing
#   bash scripts/prod_deploy_app_p1.sh             # migrate + restart + checks
#
# What it does, in order:
#   1. migrate_app_p1   (app_refresh_tokens, push_devices + users app-version columns) [dry → real]
#   2. restart_and_check.sh   (check_schema → restart orbitads → poll /health)
#   3. smoke tests: GET /health → 200; GET /v/doesnotexist → 404 (share page still live)

set -euo pipefail

PYTHON=/home/ubuntu/orbitads/venv/bin/python
BACKEND_DIR=/home/ubuntu/orbitads/backend

DRY_RUN=false
if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=true
fi

echo "=============================="
echo " DealersOrbit app-p1 S1 deploy"
echo " dry_run=$DRY_RUN"
echo "=============================="
echo ""

cd "$BACKEND_DIR"

# ── Step 1: app_refresh_tokens + push_devices + users app-version columns ─────
echo ">> Step 1: migrate_app_p1"
if $DRY_RUN; then
  $PYTHON -m scripts.migrate_app_p1 --dry-run
else
  $PYTHON -m scripts.migrate_app_p1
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
echo ">> Step 3a: smoke test GET /health (expect 200)"
H=$(curl -s -o /dev/null -w "%{http_code}" https://api.dealersorbit.com/health || echo "FAIL")
echo "   HTTP $H"

echo ">> Step 3b: smoke test GET /v/doesnotexist (expect 404 + 'Link not found')"
SMOKE_CODE=$(curl -s -o /tmp/_app_smoke.html -w "%{http_code}" https://api.dealersorbit.com/v/doesnotexist || echo "FAIL")
echo "   HTTP $SMOKE_CODE"
if [[ "$SMOKE_CODE" == "404" ]] && grep -qi "Link not found" /tmp/_app_smoke.html; then
  echo "   OK — share page is live."
else
  echo "   WARNING — expected 404 + 'Link not found'. Inspect /tmp/_app_smoke.html and the logs."
fi
rm -f /tmp/_app_smoke.html
echo ""

echo "=============================="
echo " Deploy complete."
echo ""
echo " Verify (psql into RDS):"
echo "   \\d app_refresh_tokens    \\d push_devices"
echo "   \\d users   → last_app_version / last_app_platform present"
echo " App sign-in (no device needed):"
echo "   # login with client=app returns refresh_token:"
echo "   curl -s -X POST https://api.dealersorbit.com/api/v1/auth/login \\"
echo "     -d 'username=<email>&password=<pw>&client=app' | python3 -m json.tool"
echo "=============================="
echo ""
echo "ROLLBACK (if needed):"
echo "  - Code: git revert the app-p1 S1 commit, then bash scripts/restart_and_check.sh."
echo "  - Tables/columns: harmless to leave (unused if code reverted). To drop:"
echo "      DROP TABLE app_refresh_tokens; DROP TABLE push_devices;"
echo "      ALTER TABLE users DROP COLUMN last_app_version, DROP COLUMN last_app_platform;"
