#!/usr/bin/env bash
# Prod deploy for DealersOrbit — step 4, Session 2 (practice engine, appointment
# prep, activity logging, purge cron).
# Run from EC2: ssh -i ~/.ssh/orbitads-key.pem ubuntu@50.19.170.160
#
# IMPORTANT (Before-any-push rule): this session adds NO new migration and NO new
# Python deps. The schema (practice_sessions / practice_turns / appointment_preps /
# dealership_activity_events + dealerships add-on columns) was already created by
# step-4 S1's migrate_step4_practice.py, which was deployed 2026-12-05. Pushing
# master deploys S2's code on the next `git pull`. If ANY earlier unpushed commit is
# carried along, re-check its migrations before running this.
#
# BEFORE running this script (in order):
#   1. From the Mac, push the step-4 S2 commit to origin/master:
#        cd ~/Desktop/dealersorbit/orbitads && git push origin master
#   2. On EC2, pull it:
#        cd ~/orbitads && git pull origin master
#   3. No pip install needed (anthropic/httpx/boto3/asyncpg/slowapi already installed).
#   4. Dashboard (SEPARATE repo, Netlify): the Analytics RATES change deploys when the
#        dashboard repo is pushed + rebuilt on Netlify — not part of this script.
#
# Then run this script:
#   chmod +x scripts/prod_deploy_step4_s2.sh
#   bash scripts/prod_deploy_step4_s2.sh --dry-run   # preview, change nothing
#   bash scripts/prod_deploy_step4_s2.sh             # install cron + restart + checks
#
# What it does, in order:
#   1. (idempotent re-run of migrate_step4_practice — safe no-op if already applied) [dry → real]
#   2. install the daily purge cron (WITH a log redirect — unlike the failure-alert cron)
#   3. restart_and_check.sh (check_schema → restart orbitads → poll /health)

set -euo pipefail

PYTHON=/home/ubuntu/orbitads/venv/bin/python
BACKEND_DIR=/home/ubuntu/orbitads/backend
LOG_DIR=/home/ubuntu/orbitads/logs
CRON_LINE="30 4 * * * cd $BACKEND_DIR && $PYTHON -m app.services.purge_practice_data >> $LOG_DIR/purge_practice.log 2>&1"

DRY_RUN=false
if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=true
fi

echo "=============================="
echo " DealersOrbit step-4 S2 deploy"
echo " dry_run=$DRY_RUN"
echo "=============================="
echo ""

cd "$BACKEND_DIR"

# ── Step 1: schema (idempotent; already applied in S1 — expect all no-ops) ────
echo ">> Step 1: migrate_step4_practice (idempotent — safe no-op if already applied)"
if $DRY_RUN; then
  $PYTHON -m scripts.migrate_step4_practice --dry-run
else
  $PYTHON -m scripts.migrate_step4_practice
fi
echo ""

# ── Step 2: daily purge cron (with log redirect) ─────────────────────────────
echo ">> Step 2: install daily purge cron (04:30 UTC)"
echo "   line: $CRON_LINE"
if $DRY_RUN; then
  echo "   (--dry-run: cron not installed)"
else
  mkdir -p "$LOG_DIR"
  # Idempotent: drop any existing purge_practice_data line, then add ours.
  ( crontab -l 2>/dev/null | grep -v 'purge_practice_data' ; echo "$CRON_LINE" ) | crontab -
  echo "   installed. Current crontab:"
  crontab -l | sed 's/^/     /'
fi
echo ""

if $DRY_RUN; then
  echo "=============================="
  echo " Dry run complete. No changes made."
  echo " Re-run without --dry-run to apply."
  echo "=============================="
  exit 0
fi

# ── Step 3: Schema check + restart + health poll ─────────────────────────────
echo ">> Step 3: Schema check + restart + health check..."
bash "$BACKEND_DIR/scripts/restart_and_check.sh"
echo ""

echo "=============================="
echo " Deploy complete."
echo ""
echo " Verify:"
echo "   # practice endpoints live (use a real Dealership-rep prod token):"
echo "   #   curl -s https://api.dealersorbit.com/api/v1/practice/sessions -H 'Authorization: Bearer <token>'"
echo "   # purge cron present:"
echo "   #   crontab -l | grep purge_practice_data"
echo "   # (after it first runs) log exists:"
echo "   #   tail $LOG_DIR/purge_practice.log"
echo "=============================="
echo ""
echo "OPTIONAL (recommended): add an S3 lifecycle rule to expire practice TTS audio."
echo "  Practice audio is cached under the private prefix practice/* with no lifecycle."
echo "  Add a 30-day expiration rule on prefix 'practice/' in the orbitads-media-dev"
echo "  bucket (us-east-2) so old session audio doesn't accumulate. No code change."
echo ""
echo "ROLLBACK (if needed):"
echo "  - Code: git revert the step-4 S2 commit, then bash scripts/restart_and_check.sh."
echo "  - Cron: crontab -l | grep -v purge_practice_data | crontab -"
echo "  - No schema to roll back (S2 added none)."
