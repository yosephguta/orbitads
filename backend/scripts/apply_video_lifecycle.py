"""
Apply the 90-day S3 lifecycle rule for private videos (step 3).

New final videos are stored under the private `videos/<uuid>/` prefix. This script
adds (merges) a single lifecycle rule `expire-private-videos-90d` that deletes
objects under `videos/` 90 days after creation.

Why merge (read → modify → write): the S3 API
`put-bucket-lifecycle-configuration` REPLACES the entire lifecycle configuration.
So we must read the current config, keep every existing rule verbatim, drop only a
previous copy of OUR rule (idempotent re-runs), append our rule, and write it back.
We never remove an existing rule.

Usage (run from ~/orbitads/backend):
    python -m scripts.apply_video_lifecycle            # dry run (default): print before/after, write nothing
    python -m scripts.apply_video_lifecycle --apply    # actually write the merged config

Reads creds/bucket/region from backend/.env (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY,
AWS_REGION, S3_BUCKET_NAME). As of 2026-11-25 the bucket has NO lifecycle config yet
(NoSuchLifecycleConfiguration) — handled as an empty rule set.
"""
import argparse
import json
import os
import sys
from pathlib import Path

# --- Explicit .env load so this works regardless of CWD (matches check_schema.py) ---
_env_path = Path(__file__).resolve().parent.parent / ".env"
if _env_path.exists():
    from dotenv import load_dotenv
    load_dotenv(_env_path, override=False)

import boto3  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402

RULE_ID = "expire-private-videos-90d"
PREFIX = "videos/"
EXPIRE_DAYS = 90

# The merged rule we ensure is present. Uses `Filter` (current API) rather than the
# deprecated top-level `Prefix`.
OUR_RULE = {
    "ID": RULE_ID,
    "Filter": {"Prefix": PREFIX},
    "Status": "Enabled",
    "Expiration": {"Days": EXPIRE_DAYS},
}


def _client():
    region = os.getenv("AWS_REGION") or "us-east-2"
    return boto3.client(
        "s3",
        aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID"),
        aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY"),
        region_name=region,
    )


def _get_existing_rules(s3, bucket):
    """Return the current lifecycle rules (list), or [] if none configured."""
    try:
        resp = s3.get_bucket_lifecycle_configuration(Bucket=bucket)
        return resp.get("Rules", [])
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "NoSuchLifecycleConfiguration":
            return []
        raise


def main():
    parser = argparse.ArgumentParser(description="Merge the 90-day videos/ lifecycle rule into the S3 bucket.")
    parser.add_argument("--apply", action="store_true", help="Actually write the merged config (default is dry run).")
    args = parser.parse_args()

    bucket = os.getenv("S3_BUCKET_NAME")
    if not bucket:
        print("ERROR: S3_BUCKET_NAME not set in .env", file=sys.stderr)
        sys.exit(1)
    region = os.getenv("AWS_REGION") or "us-east-2"

    s3 = _client()

    print(f"Bucket : {bucket}")
    print(f"Region : {region}")
    print(f"Rule   : {RULE_ID}  (prefix='{PREFIX}', expire after {EXPIRE_DAYS} days)")
    print(f"Mode   : {'APPLY' if args.apply else 'DRY RUN (no write)'}")
    print()

    existing = _get_existing_rules(s3, bucket)
    print("=== BEFORE (existing rules) ===")
    print(json.dumps(existing, indent=2, default=str) if existing else "(no lifecycle configuration)")
    print()

    # Merge: keep every existing rule except a previous copy of ours; then append ours.
    kept = [r for r in existing if r.get("ID") != RULE_ID]
    dropped = len(existing) - len(kept)
    if dropped:
        print(f"(replacing existing '{RULE_ID}' rule — idempotent re-run)")
    merged = kept + [OUR_RULE]

    print("=== AFTER (merged rules to write) ===")
    print(json.dumps(merged, indent=2, default=str))
    print()

    # Safety: we must never drop a rule the user had (other than our own replacement).
    other_before = sorted(r.get("ID", "") for r in existing if r.get("ID") != RULE_ID)
    other_after = sorted(r.get("ID", "") for r in merged if r.get("ID") != RULE_ID)
    if other_before != other_after:
        print("ERROR: refusing to write — a non-'{0}' rule would be lost.".format(RULE_ID), file=sys.stderr)
        print(f"  before (other rules): {other_before}", file=sys.stderr)
        print(f"  after  (other rules): {other_after}", file=sys.stderr)
        sys.exit(1)

    if not args.apply:
        print("DRY RUN — nothing written. Re-run with --apply to write the config above.")
        return

    s3.put_bucket_lifecycle_configuration(
        Bucket=bucket,
        LifecycleConfiguration={"Rules": merged},
    )
    print("APPLIED. Verifying…")
    verify = _get_existing_rules(s3, bucket)
    ok = any(r.get("ID") == RULE_ID for r in verify)
    print(json.dumps(verify, indent=2, default=str))
    print("\nOK — rule present." if ok else "\nWARNING — rule not found after write!")
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
