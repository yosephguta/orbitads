"""
Unit tests for scripts/apply_video_lifecycle.merge_rules (step A, Part 1).

Pure merge logic, no S3: an unrelated rule is kept, both our rules are added, and a
re-run (config already containing our rules) is a no-op.

Run:  cd orbitads/backend && python -m pytest tests/test_lifecycle_merge.py -q
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.apply_video_lifecycle import merge_rules, RULES, OUR_IDS


def _ids(rules):
    return sorted(r["ID"] for r in rules)


def test_empty_config_gets_both_rules():
    merged, dropped = merge_rules([])
    assert _ids(merged) == sorted(OUR_IDS)
    assert dropped == []
    # Both rules present with the right prefixes/days.
    by_id = {r["ID"]: r for r in merged}
    assert by_id["expire-private-videos-90d"]["Filter"]["Prefix"] == "videos/"
    assert by_id["expire-private-videos-90d"]["Expiration"]["Days"] == 90
    assert by_id["expire-practice-audio-30d"]["Filter"]["Prefix"] == "practice/"
    assert by_id["expire-practice-audio-30d"]["Expiration"]["Days"] == 30


def test_unrelated_rule_is_kept():
    other = {
        "ID": "archive-exports-180d",
        "Filter": {"Prefix": "exports/"},
        "Status": "Enabled",
        "Expiration": {"Days": 180},
    }
    merged, dropped = merge_rules([other])
    assert dropped == []
    assert "archive-exports-180d" in _ids(merged)
    assert set(OUR_IDS).issubset(set(_ids(merged)))
    # The unrelated rule is kept verbatim.
    assert any(r == other for r in merged)


def test_rerun_is_a_no_op():
    # Start from a config that already contains our rules + an unrelated one.
    other = {"ID": "keep-me", "Filter": {"Prefix": "x/"}, "Status": "Enabled", "Expiration": {"Days": 7}}
    existing = [other] + [dict(r) for r in RULES]
    merged, dropped = merge_rules(existing)
    # Both of ours were "dropped" (replaced) then re-added — net content is identical.
    assert sorted(dropped) == sorted(OUR_IDS)
    assert _ids(merged) == sorted(["keep-me"] + list(OUR_IDS))
    # No duplicate rule ids.
    assert len(_ids(merged)) == len(set(_ids(merged)))
    # Idempotent: merging again yields the same id set.
    merged2, _ = merge_rules(merged)
    assert _ids(merged2) == _ids(merged)


def test_stale_copy_of_our_rule_is_replaced_not_duplicated():
    stale = {
        "ID": "expire-private-videos-90d",
        "Filter": {"Prefix": "videos/"},
        "Status": "Disabled",          # stale/wrong — should be replaced by the canonical Enabled rule
        "Expiration": {"Days": 365},
    }
    merged, dropped = merge_rules([stale])
    assert dropped == ["expire-private-videos-90d"]
    by_id = {r["ID"]: r for r in merged}
    assert by_id["expire-private-videos-90d"]["Status"] == "Enabled"
    assert by_id["expire-private-videos-90d"]["Expiration"]["Days"] == 90
    # practice rule added too.
    assert "expire-practice-audio-30d" in by_id
