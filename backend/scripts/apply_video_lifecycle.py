"""
Apply the S3 lifecycle rules for DealersOrbit media (steps 3 + A).

Manages TWO rules, merged into the bucket's lifecycle config (never removing other
rules the bucket already has):
  - `expire-private-videos-90d`   — prefix `videos/`   (private final videos), 90 days
  - `expire-practice-audio-30d`   — prefix `practice/` (cached practice TTS mp3s), 30 days

Why merge (read → modify → write): the S3 API
`put-bucket-lifecycle-configuration` REPLACES the entire lifecycle configuration.
So we read the current config, keep every existing rule verbatim, drop only previous
copies of OUR two rules (idempotent re-runs), append ours, and write it back. We
never remove an existing rule we didn't author.

Usage (run from ~/orbitads/backend):
    python -m scripts.apply_video_lifecycle            # dry run (default): print before/after, write nothing
    python -m scripts.apply_video_lifecycle --apply    # actually write the merged config

Env vars: read from backend/.env with `dotenv_values` and upper-cased, so this works
whether the .env uses UPPER or lower-case keys (prod .env keys are LOWERCASE — see
reports/2026-12-05-step3-s3-session.md; the old os.getenv calls returned None on prod).
Creds/bucket/region are passed explicitly to boto3 (AWS_ACCESS_KEY_ID,
AWS_SECRET_ACCESS_KEY, AWS_REGION, S3_BUCKET_NAME). As of 2026-11-25 the bucket had NO
lifecycle config yet (NoSuchLifecycleConfiguration) — handled as an empty rule set.
"""
import argparse
import json
import os
import sys
from pathlib import Path

# --- Case-insensitive .env load: works regardless of CWD and regardless of whether
# the .env keys are UPPER or lower case (prod is lowercase). dotenv_values reads the
# file without mutating os.environ; we upper-case every key into our own lookup. We
# fall back to os.environ (also upper-cased) so a real environment variable still wins
# if .env is absent.
from dotenv import dotenv_values  # noqa: E402

_ENV_PATH = Path(__file__).resolve().parent.parent / ".env"


def _load_env() -> dict:
    env = {}
    # os.environ first (real env), then .env file values override only if present.
    for k, v in os.environ.items():
        if v is not None:
            env[k.upper()] = v
    if _ENV_PATH.exists():
        for k, v in dotenv_values(_ENV_PATH).items():
            if v is not None:
                env[k.upper()] = v
    return env


import boto3  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402

# The two rules we ensure are present. Uses `Filter` (current API) rather than the
# deprecated top-level `Prefix`.
RULES = [
    {
        "ID": "expire-private-videos-90d",
        "Filter": {"Prefix": "videos/"},
        "Status": "Enabled",
        "Expiration": {"Days": 90},
    },
    {
        "ID": "expire-practice-audio-30d",
        "Filter": {"Prefix": "practice/"},
        "Status": "Enabled",
        "Expiration": {"Days": 30},
    },
]
OUR_IDS = {r["ID"] for r in RULES}


def _client(env: dict):
    region = env.get("AWS_REGION") or "us-east-2"
    return boto3.client(
        "s3",
        aws_access_key_id=env.get("AWS_ACCESS_KEY_ID"),
        aws_secret_access_key=env.get("AWS_SECRET_ACCESS_KEY"),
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


def merge_rules(existing):
    """Pure merge: keep every existing rule except previous copies of OUR rules, then
    append ours. Returns (merged, dropped_ids). Unit-testable without S3."""
    kept = [r for r in existing if r.get("ID") not in OUR_IDS]
    dropped = [r.get("ID") for r in existing if r.get("ID") in OUR_IDS]
    merged = kept + [dict(r) for r in RULES]
    return merged, dropped


def main():
    parser = argparse.ArgumentParser(
        description="Merge the videos/ (90d) + practice/ (30d) lifecycle rules into the S3 bucket."
    )
    parser.add_argument("--apply", action="store_true", help="Actually write the merged config (default is dry run).")
    args = parser.parse_args()

    env = _load_env()
    bucket = env.get("S3_BUCKET_NAME")
    if not bucket:
        print("ERROR: S3_BUCKET_NAME not set in .env/environment", file=sys.stderr)
        sys.exit(1)
    region = env.get("AWS_REGION") or "us-east-2"

    s3 = _client(env)

    print(f"Bucket : {bucket}")
    print(f"Region : {region}")
    for r in RULES:
        print(f"Rule   : {r['ID']}  (prefix='{r['Filter']['Prefix']}', expire after {r['Expiration']['Days']} days)")
    print(f"Mode   : {'APPLY' if args.apply else 'DRY RUN (no write)'}")
    print()

    existing = _get_existing_rules(s3, bucket)
    print("=== BEFORE (existing rules) ===")
    print(json.dumps(existing, indent=2, default=str) if existing else "(no lifecycle configuration)")
    print()

    merged, dropped = merge_rules(existing)
    if dropped:
        print(f"(replacing existing copies of our rules — idempotent re-run: {dropped})")

    print("=== AFTER (merged rules to write) ===")
    print(json.dumps(merged, indent=2, default=str))
    print()

    # Safety: we must never drop a rule the user had (other than our own replacements).
    other_before = sorted(r.get("ID", "") for r in existing if r.get("ID") not in OUR_IDS)
    other_after = sorted(r.get("ID", "") for r in merged if r.get("ID") not in OUR_IDS)
    if other_before != other_after:
        print("ERROR: refusing to write — a rule we don't own would be lost.", file=sys.stderr)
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
    present = {r.get("ID") for r in verify}
    ok = OUR_IDS.issubset(present)
    print(json.dumps(verify, indent=2, default=str))
    print("\nOK — both rules present." if ok else f"\nWARNING — missing rule(s): {OUR_IDS - present}")
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
