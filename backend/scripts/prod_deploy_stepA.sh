#!/usr/bin/env bash
# Prod deploy for DealersOrbit — Step A (manager visibility: dashboard insights
# backend, add-on return URL, Monday-email sections, lifecycle for practice audio).
# Run from EC2: ssh -i ~/.ssh/orbitads-key.pem ubuntu@50.19.170.160
#
# IMPORTANT (Before-any-push rule): Step A adds NO new migration, NO new columns/
# tables, and NO new Python deps. It's all new read-only routes + services + an email
# render + a lifecycle-script fix. The tables it reads (practice_sessions, video_shares,
# video_share_events, dealership_activity_events, appointment_preps) already exist in
# prod (step-3 + step-4 migrations, deployed 2026-11-27 / 2026-12-05).
#
# >>> Before running this script, run the CLAUDE.md "Before any push" audit on the
#     backend and confirm every unpushed commit's migrations are accounted for:
#       cd ~/Desktop/dealersorbit/orbitads && git log origin/master..HEAD --stat
#     As of this session the ONLY unpushed backend commit is Step A (zero migrations).
#
# BEFORE running this script (in order):
#   1. From the Mac, push the Step A commit:
#        cd ~/Desktop/dealersorbit/orbitads && git push origin master
#   2. On EC2, pull it:
#        cd ~/orbitads && git pull origin master
#   3. No pip install needed.
#   4. Dashboard (SEPARATE repo, Netlify) deploys in Session 3 AFTER this backend is live.
#
# Then run this script:
#   chmod +x scripts/prod_deploy_stepA.sh
#   bash scripts/prod_deploy_stepA.sh --dry-run    # preview everything, change nothing
#   bash scripts/prod_deploy_stepA.sh              # schema check + restart + health poll
#
# What it does, in order:
#   1. No migration (Step A adds none). Re-runs the step-4 migration idempotently as a
#      safe no-op so the schema is provably current.
#   2. S3 lifecycle DRY RUN (videos/ 90d + practice/ 30d) — prints the merged config but
#      writes NOTHING. The real --apply is a SEPARATE, clearly-labeled manual step below,
#      run only AFTER Yoseph reads the dry run.
#   3. restart_and_check.sh (check_schema → restart orbitads → poll /health).

set -euo pipefail

PYTHON=/home/ubuntu/orbitads/venv/bin/python
BACKEND_DIR=/home/ubuntu/orbitads/backend

DRY_RUN=false
if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=true
fi

echo "=============================="
echo " DealersOrbit Step A deploy"
echo " dry_run=$DRY_RUN"
echo "=============================="
echo ""

cd "$BACKEND_DIR"

# ── Step 1: schema (Step A adds NONE; re-run step-4 migration as a no-op) ─────
echo ">> Step 1: no Step A migration. Re-running migrate_step4_practice (idempotent no-op)."
if $DRY_RUN; then
  $PYTHON -m scripts.migrate_step4_practice --dry-run || echo "   (migrate dry-run not supported — skip; it's IF NOT EXISTS anyway)"
else
  $PYTHON -m scripts.migrate_step4_practice
fi
echo ""

# ── Step 2: S3 lifecycle DRY RUN (never writes here) ─────────────────────────
echo ">> Step 2: S3 lifecycle DRY RUN (videos/ 90d + practice/ 30d). Writes NOTHING."
echo "   Reads creds case-insensitively from backend/.env (prod keys are lowercase)."
$PYTHON -m scripts.apply_video_lifecycle            # dry run is the default (no --apply)
echo ""
echo "   >>> Review the 'AFTER (merged rules to write)' block above. It must keep every"
echo "       existing rule and add expire-private-videos-90d + expire-practice-audio-30d."
echo "       Then run the SEPARATE apply step (Step 2b) below."
echo ""

if $DRY_RUN; then
  echo "=============================="
  echo " Dry run complete. No changes made (no restart, no S3 write)."
  echo " Re-run without --dry-run to restart the backend."
  echo "=============================="
  exit 0
fi

# ── Step 3: Schema check + restart + health poll ─────────────────────────────
echo ">> Step 3: Schema check + restart + health check..."
bash "$BACKEND_DIR/scripts/restart_and_check.sh"
echo ""

echo "=============================="
echo " Backend deploy complete."
echo ""
echo " Step 2b — S3 LIFECYCLE APPLY (MANUAL, run ONLY after reading the dry run above):"
echo "   cd $BACKEND_DIR && $PYTHON -m scripts.apply_video_lifecycle --apply"
echo "   (merges videos/ 90d + practice/ 30d into orbitads-media-dev, us-east-2;"
echo "    never removes an existing rule; verifies both are present after writing.)"
echo ""
echo " Verify the new routes are live (unauthenticated → 401/403 = deployed, 404 = missing):"
echo "   for p in \\"
echo "     /api/v1/manager/practice /api/v1/manager/shares /api/v1/manager/cars/top \\"
echo "     /api/v1/admin/dealerships/1/practice /api/v1/admin/dealerships/1/shares \\"
echo "     /api/v1/admin/dealerships/1/cars/top ; do"
echo "     echo -n \"\$p -> \"; curl -s -o /dev/null -w '%{http_code}\\n' https://api.dealersorbit.com\$p; done"
echo ""
echo "ROLLBACK (if needed):"
echo "  - Code: git revert the Step A commit, then bash scripts/restart_and_check.sh."
echo "  - No schema to roll back (Step A added none)."
echo "  - S3 lifecycle: re-run apply_video_lifecycle after editing RULES, or remove a rule"
echo "    via the AWS console (the script never deletes rules it doesn't own)."
echo "=============================="
