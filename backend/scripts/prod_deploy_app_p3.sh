#!/usr/bin/env bash
# Prod deploy for DealersOrbit — app phase 3, session 1 (backend: push alerts + app support).
# Run from EC2: ssh -i ~/.ssh/orbitads-key.pem ubuntu@50.19.170.160
#
# BEFORE running this script (do these first, in order):
#   1. From the Mac, push the backend commit to origin/master:
#        cd ~/Desktop/dealersorbit/orbitads && git push origin master
#   2. On EC2, pull it:
#        cd ~/orbitads && git pull origin master
#   3. No new pip deps this session (httpx/asyncpg/sqlmodel already installed;
#      json/datetime are stdlib). If requirements.txt ever changes, install into the
#      SERVICE venv first: /home/ubuntu/orbitads/venv/bin/pip install -r backend/requirements.txt
#
# Then run this script (from ~/orbitads/backend):
#   chmod +x scripts/prod_deploy_app_p3.sh
#   bash scripts/prod_deploy_app_p3.sh --dry-run   # preview the migration + cron, change nothing
#   bash scripts/prod_deploy_app_p3.sh             # migrate → install cron → restart + check
#
# What it does, in order:
#   1. migrate_app_p3   (users.default_video_theme + app_price_display, jobs.ready_push_sent_at,
#                        push_receipts table)                                      [dry → real]
#   2. install the receipts-recheck cron (every 15 min, WITH a log redirect)
#   3. restart_and_check.sh   (check_schema → restart orbitads → poll /health)
#
# All backend changes are additive/backward-compatible — the extension and old app
# builds are unaffected. EXPO_ACCESS_TOKEN is already live on prod (set in app phase 1
# S4), so the push alerts send for real the moment the code is live.

set -euo pipefail

PYTHON=/home/ubuntu/orbitads/venv/bin/python
BACKEND_DIR=/home/ubuntu/orbitads/backend
LOG_DIR=/home/ubuntu/orbitads/logs
# Receipts-recheck cron — every 15 minutes, WITH a log redirect (like the purge cron,
# unlike the failure-alert cron which has none).
CRON_LINE="*/15 * * * * cd $BACKEND_DIR && $PYTHON -m app.services.push_receipts >> $LOG_DIR/push_receipts.log 2>&1"

DRY_RUN=false
if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=true
fi

echo "=============================="
echo " DealersOrbit app phase-3 S1 deploy"
echo " dry_run=$DRY_RUN"
echo "=============================="
echo ""

cd "$BACKEND_DIR"

# ── Step 1: migration ─────────────────────────────────────────────────────────
echo ">> Step 1: migrate_app_p3 (user cols + jobs.ready_push_sent_at + push_receipts)"
if $DRY_RUN; then
  $PYTHON -m scripts.migrate_app_p3 --dry-run
else
  $PYTHON -m scripts.migrate_app_p3
fi
echo ""

# ── Step 2: receipts-recheck cron (with log redirect) ─────────────────────────
echo ">> Step 2: install receipts-recheck cron (every 15 min)"
echo "   line: $CRON_LINE"
if $DRY_RUN; then
  echo "   (--dry-run: cron not installed)"
else
  mkdir -p "$LOG_DIR"
  # Idempotent: drop any existing push_receipts line, then add ours.
  ( crontab -l 2>/dev/null | grep -v 'app.services.push_receipts' ; echo "$CRON_LINE" ) | crontab -
  echo "   installed. Current crontab:"
  crontab -l | sed 's/^/     /'
fi
echo ""

# ── Step 3: schema check + restart ────────────────────────────────────────────
echo ">> Step 3: restart_and_check.sh (check_schema → restart orbitads → /health)"
if $DRY_RUN; then
  bash "$BACKEND_DIR/scripts/restart_and_check.sh" --dry-run
else
  bash "$BACKEND_DIR/scripts/restart_and_check.sh"
fi
echo ""

echo "Done."
echo ""
echo "Verify after a real (non-dry) run:"
echo "   # new columns + table:"
echo "   #   psql \"\$DATABASE_URL\" -c '\\d users'   (default_video_theme, app_price_display)"
echo "   #   psql \"\$DATABASE_URL\" -c '\\d jobs'    (ready_push_sent_at)"
echo "   #   psql \"\$DATABASE_URL\" -c '\\d push_receipts'"
echo "   # /auth/me now returns effective_video_theme:"
echo "   #   curl -s -X POST https://api.dealersorbit.com/api/v1/auth/login -d 'username=<e>&password=<p>&client=app' | python3 -m json.tool | grep -i token"
echo "   # cron present:"
echo "   #   crontab -l | grep push_receipts"
echo "   #   tail $LOG_DIR/push_receipts.log"
echo ""
echo "Rollback: git revert the app-p3 commit + bash scripts/restart_and_check.sh."
echo "  The new columns/table are harmless to leave (nullable / unused by reverted code);"
echo "  remove the cron with: crontab -l | grep -v app.services.push_receipts | crontab -"
