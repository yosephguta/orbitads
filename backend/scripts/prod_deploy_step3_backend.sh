#!/usr/bin/env bash
# Prod deploy for DealersOrbit — step 3 backend (private video storage + share links).
# Run from EC2: ssh -i ~/.ssh/orbitads-key.pem ubuntu@50.19.170.160
#
# BEFORE running this script (do these first, in order):
#   1. From the Mac, push the step-3 backend commit to origin/master:
#        cd ~/Desktop/dealersorbit/orbitads && git push origin master
#   2. On EC2, pull it:
#        cd ~/orbitads && git pull origin master
#   3. No pip install needed — step 3 adds NO new dependencies (secrets/hashlib/html
#      are stdlib; slowapi/boto3/asyncpg already installed).
#
# Then run this script:
#   chmod +x scripts/prod_deploy_step3_backend.sh
#   bash scripts/prod_deploy_step3_backend.sh --dry-run   # preview everything, change nothing
#   bash scripts/prod_deploy_step3_backend.sh             # migrate + lifecycle + restart + smoke
#
# What it does, in order:
#   1. migrate_step3_video_shares  (creates video_shares + video_share_events)  [dry → real]
#   2. apply_video_lifecycle.py    (merges the 90-day videos/ S3 lifecycle rule) [dry → --apply]
#   3. restart_and_check.sh        (check_schema → restart orbitads → poll /health)
#   4. smoke test: GET https://api.dealersorbit.com/v/doesnotexist → 404 share page
#
# SHARE_BASE_URL: prod needs NO .env change — config default is already
# https://dealersorbit.com. (Dev .env points it at http://localhost:8000.)
#
# Safe to deploy before the extension: all new endpoints are additive, and private
# storage for NEW videos goes live immediately (Part 1 checklist already passed).

set -euo pipefail

PYTHON=/home/ubuntu/orbitads/venv/bin/python
BACKEND_DIR=/home/ubuntu/orbitads/backend

DRY_RUN=false
if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=true
fi

echo "=============================="
echo " DealersOrbit step-3 backend deploy"
echo " dry_run=$DRY_RUN"
echo "=============================="
echo ""

cd "$BACKEND_DIR"

# ── Step 1: video share tables migration ────────────────────────────────────
# Creates video_shares + video_share_events (idempotent: CREATE ... IF NOT EXISTS).
echo ">> Step 1: migrate_step3_video_shares"
if $DRY_RUN; then
  $PYTHON -m scripts.migrate_step3_video_shares --dry-run
else
  $PYTHON -m scripts.migrate_step3_video_shares
fi
echo ""

# ── Step 2: 90-day S3 lifecycle for private videos ──────────────────────────
# Merges rule expire-private-videos-90d (prefix videos/, expire 90 days) into the
# bucket's lifecycle config. Reads/merges existing rules first — never drops one.
echo ">> Step 2: apply_video_lifecycle"
if $DRY_RUN; then
  $PYTHON -m scripts.apply_video_lifecycle            # dry run is the default
else
  $PYTHON -m scripts.apply_video_lifecycle --apply
fi
echo ""

if $DRY_RUN; then
  echo "=============================="
  echo " Dry run complete. No changes made."
  echo " Re-run without --dry-run to apply."
  echo "=============================="
  exit 0
fi

# ── Step 3: Schema check + restart + health poll ────────────────────────────
echo ">> Step 3: Schema check + restart + health check..."
bash "$BACKEND_DIR/scripts/restart_and_check.sh"
echo ""

# ── Step 4: smoke test — public share page serves a 404 for an unknown token ─
echo ">> Step 4: smoke test GET /v/doesnotexist (expect 404 + 'Link not found' page)"
SMOKE_CODE=$(curl -s -o /tmp/_step3_smoke.html -w "%{http_code}" https://api.dealersorbit.com/v/doesnotexist || echo "FAIL")
echo "   HTTP $SMOKE_CODE"
if [[ "$SMOKE_CODE" == "404" ]] && grep -qi "Link not found" /tmp/_step3_smoke.html; then
  echo "   OK — share page is live and serving the 404 template."
else
  echo "   WARNING — expected 404 + 'Link not found'. Inspect /tmp/_step3_smoke.html and the service logs."
fi
rm -f /tmp/_step3_smoke.html
echo ""

echo "=============================="
echo " Deploy complete."
echo ""
echo " Verify:"
echo "   # tables exist (psql into RDS):  \\d video_shares   \\d video_share_events"
echo "   # lifecycle rule present:"
echo "   #   aws s3api get-bucket-lifecycle-configuration --bucket orbitads-media-dev --region us-east-2"
echo "   #   → contains rule 'expire-private-videos-90d' (prefix videos/, 90 days)"
echo "   # share page 404:  curl -s https://api.dealersorbit.com/v/doesnotexist | grep 'Link not found'"
echo ""
echo " THEN (only after the above is green) push the website repo so dealersorbit.com/v/* proxies in:"
echo "   cd ~/Desktop/dealersorbit/website && git push origin master"
echo "   # verify:  curl -s https://dealersorbit.com/v/doesnotexist | grep 'Link not found'"
echo "=============================="

echo ""
echo "ROLLBACK (if needed):"
echo "  - Code: git revert the step-3 commit, then bash scripts/restart_and_check.sh."
echo "  - Tables: harmless to leave (unused if code reverted). To drop:"
echo "      DROP TABLE video_share_events; DROP TABLE video_shares;"
echo "  - Lifecycle: re-run apply_video_lifecycle after removing the rule, or in the S3 console"
echo "    delete only the 'expire-private-videos-90d' rule (leave others)."
echo "  - Website: git revert the _redirects commit and push."
