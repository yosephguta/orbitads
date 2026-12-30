#!/usr/bin/env bash
# Prod deploy for DealersOrbit — phase-3 polish (2026-12-29).
# Run from EC2: ssh -i ~/.ssh/orbitads-key.pem ubuntu@50.19.170.160
#
# Backend changes this session (all additive / backward-compatible):
#   * item 3  held "opened" share push — new table `pending_opened_pushes` + a
#             1-minute cron (app/services/share_push_cron.py). notify_share_event
#             now holds "opened" 90s; "watched" cancels it → one alert per view.
#   * item 7  partial stock-number search in query_inventory (code only).
#   * item 8  _finalize_job never overwrites a webhook FAILED / never COMPLETES with
#             no video file (code only).
#   * item 2  price-line `detail` carried through the import service (code only; the
#             real incentive label/detail arrives when the NEXT extension release
#             re-scans — see the session report).
#
# BEFORE running this script (do these first, in order):
#   1. From the Mac, push the backend commit to origin/master:
#        cd ~/Desktop/dealersorbit/orbitads && git push origin master
#   2. On EC2, pull it:
#        cd ~/orbitads && git pull origin master
#   3. No new pip deps (asyncpg/sqlmodel/httpx already installed; the rest is stdlib).
#      If requirements.txt ever changes, install into the SERVICE venv FIRST:
#        /home/ubuntu/orbitads/venv/bin/pip install -r backend/requirements.txt
#
# Then run this script (from ~/orbitads/backend):
#   chmod +x scripts/prod_deploy_phase3_polish.sh
#   bash scripts/prod_deploy_phase3_polish.sh --dry-run   # preview migration + cron, change nothing
#   bash scripts/prod_deploy_phase3_polish.sh             # migrate → install cron → restart + check
#
# What it does, in order:
#   1. migrate_phase3_polish   (CREATE TABLE pending_opened_pushes)        [dry → real]
#   2. install the held-opened-push cron (every 1 min, WITH a log redirect)
#   3. restart_and_check.sh    (check_schema → restart orbitads → poll /health)

set -euo pipefail

PYTHON=/home/ubuntu/orbitads/venv/bin/python
BACKEND_DIR=/home/ubuntu/orbitads/backend
LOG_DIR=/home/ubuntu/orbitads/logs
# Held-opened-push cron — every minute, WITH a log redirect (like the receipts cron).
CRON_LINE="* * * * * cd $BACKEND_DIR && $PYTHON -m app.services.share_push_cron >> $LOG_DIR/share_push_cron.log 2>&1"

DRY_RUN=false
if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=true
fi

echo "=============================="
echo " DealersOrbit phase-3 polish deploy"
echo " dry_run=$DRY_RUN"
echo "=============================="
echo ""

cd "$BACKEND_DIR"

# ── Step 1: migration ─────────────────────────────────────────────────────────
echo ">> Step 1: migrate_phase3_polish (CREATE TABLE pending_opened_pushes)"
if $DRY_RUN; then
  $PYTHON -m scripts.migrate_phase3_polish --dry-run
else
  $PYTHON -m scripts.migrate_phase3_polish
fi
echo ""

# ── Step 2: held-opened-push cron (with log redirect) ─────────────────────────
echo ">> Step 2: install held-opened-push cron (every 1 min)"
echo "   line: $CRON_LINE"
if $DRY_RUN; then
  echo "   (--dry-run: cron not installed)"
else
  mkdir -p "$LOG_DIR"
  # Idempotent: drop any existing share_push_cron line, then add ours.
  ( crontab -l 2>/dev/null | grep -v 'app.services.share_push_cron' ; echo "$CRON_LINE" ) | crontab -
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
echo "   #   psql \"\$DATABASE_URL\" -c '\\d pending_opened_pushes'"
echo "   #   crontab -l | grep share_push_cron"
echo "   #   tail $LOG_DIR/share_push_cron.log   (after ~1 min: a '[share_push_cron] {...}' line)"
echo ""
echo "Rollback: git revert the phase-3-polish commit + bash scripts/restart_and_check.sh."
echo "  The new table is harmless to leave (unused by reverted code). Remove the cron with:"
echo "    crontab -l | grep -v app.services.share_push_cron | crontab -"
