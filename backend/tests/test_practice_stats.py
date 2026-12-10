"""
Unit tests for app/services/practice_stats (step A, Part 2).

Covers the level/progress rules at n = 0,2,3,4,9,10,25, null skills, an improving rep,
mixed scenarios, and the team level (mean of rep levels, reps without a level excluded).

Run:  cd orbitads/backend && python -m pytest tests/test_practice_stats.py -q
"""
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services import practice_stats as ps


# ── Builders ──────────────────────────────────────────────────
BASE = datetime(2026, 10, 1)


def _session(day, scores, scenario="monthly_payment", difficulty="medium"):
    return {
        "date": BASE + timedelta(days=day),
        "scenario": scenario,
        "difficulty": difficulty,
        "scores": scores,
    }


def _one_skill(values, skill="overall", scenario="monthly_payment"):
    """A list of sessions, one per value, in ascending date order, scoring just one skill."""
    return [_session(i, {skill: v}, scenario=scenario) for i, v in enumerate(values)]


# ── level_from_values ─────────────────────────────────────────
def test_level_n0():
    assert ps.level_from_values([]) is None


def test_level_n2():
    assert ps.level_from_values([5, 7]) is None   # n < 3 → no level


def test_level_n3():
    assert ps.level_from_values([3, 6, 9]) == 6.0  # mean of last min(5,3)=3


def test_level_n4():
    assert ps.level_from_values([1, 2, 3, 4]) == 2.5  # last 4


def test_level_last5_window():
    # n=9: only last 5 count.
    vals = [1, 1, 1, 1, 6, 7, 8, 9, 10]
    assert ps.level_from_values(vals) == 8.0  # mean(6,7,8,9,10)


def test_level_n10():
    vals = list(range(1, 11))  # 1..10
    assert ps.level_from_values(vals) == 8.0  # mean(6..10)


def test_level_n25():
    vals = [5] * 20 + [10, 10, 10, 10, 10]
    assert ps.level_from_values(vals) == 10.0  # last 5 are all 10


# ── progress_from_values ──────────────────────────────────────
def test_progress_below_4_is_none():
    assert ps.progress_from_values([1, 2, 3]) is None


def test_progress_n4():
    # k = min(5, 4//2) = 2. mean(last2) - mean(first2).
    assert ps.progress_from_values([1, 2, 9, 10]) == 8.0


def test_progress_n9():
    # k = min(5, 4) = 4.
    vals = [1, 2, 3, 4, 5, 6, 7, 8, 9]
    # mean(last4=6,7,8,9=7.5) - mean(first4=1,2,3,4=2.5) = 5.0
    assert ps.progress_from_values(vals) == 5.0


def test_progress_n10():
    vals = list(range(1, 11))  # k=5: mean(6..10)=8 - mean(1..5)=3 = 5.0
    assert ps.progress_from_values(vals) == 5.0


def test_progress_n25_caps_k_at_5():
    vals = [2] * 20 + [8, 8, 8, 8, 8]  # last 5 = 8, first 5 = 2 → 6.0
    assert ps.progress_from_values(vals) == 6.0


def test_progress_can_be_negative():
    vals = [10, 10, 2, 2]  # k=2: mean(2,2)=2 - mean(10,10)=10 = -8.0
    assert ps.progress_from_values(vals) == -8.0


# ── metric_stats (series + rounding) ──────────────────────────
def test_metric_stats_trend_and_counts():
    sessions = _one_skill([4, 6, 8])
    st = ps.metric_stats(sessions, "overall")
    assert st["n"] == 3
    assert st["level"] == 6.0
    assert st["progress"] is None       # n < 4
    assert [p["value"] for p in st["trend"]] == [4, 6, 8]
    assert all(set(p) == {"date", "value", "difficulty", "scenario"} for p in st["trend"])


def test_metric_stats_rounding():
    sessions = _one_skill([1, 2, 2])  # mean = 1.666...
    assert ps.metric_stats(sessions, "overall")["level"] == 1.7


# ── null skills skipped per-skill ─────────────────────────────
def test_null_skill_skipped_only_for_that_skill():
    # 4 sessions. objection_handling is null in two of them → n=2 → no level for it,
    # but overall has all 4 → has a level.
    sessions = [
        _session(0, {"overall": 5, "objection_handling": 5}),
        _session(1, {"overall": 6, "objection_handling": None}),
        _session(2, {"overall": 7, "objection_handling": None}),
        _session(3, {"overall": 8, "objection_handling": 9}),
    ]
    oh = ps.metric_stats(sessions, "objection_handling")
    ov = ps.metric_stats(sessions, "overall")
    assert oh["n"] == 2 and oh["level"] is None        # only 2 non-null → not enough
    assert ov["n"] == 4 and ov["level"] == 6.5         # mean(5,6,7,8), last min(5,4)=4


# ── improving rep ─────────────────────────────────────────────
def test_improving_rep_level_recent_and_progress_positive():
    sessions = _one_skill(list(range(1, 11)))  # steadily improving 1→10 over 10 sessions
    rs = ps.rep_stats(sessions)
    m = rs["metrics"]["overall"]
    assert m["level"] == 8.0           # reflects the recent (last 5) sessions, not the early low ones
    assert m["progress"] == 5.0        # positive
    assert rs["overall_level"] == 8.0


# ── weakest skill ─────────────────────────────────────────────
def test_weakest_skill_lowest_leveled():
    # Give every skill a level; closing is clearly the lowest.
    sessions = []
    for i in range(5):
        sessions.append(_session(i, {
            "rapport_discovery": 8,
            "product_knowledge_value": 7,
            "objection_handling": 9,
            "payment_conversation": 6,
            "closing_next_step": 3,
            "overall": 7,
        }))
    rs = ps.rep_stats(sessions)
    assert rs["weakest_skill"]["skill"] == "closing_next_step"
    assert rs["weakest_skill"]["level"] == 3.0


def test_weakest_skill_none_when_no_levels():
    # Only 2 sessions → no skill reaches a level → weakest is None.
    sessions = _one_skill([5, 6], skill="closing_next_step")
    rs = ps.rep_stats(sessions)
    assert rs["weakest_skill"] is None


# ── mixed scenarios ───────────────────────────────────────────
def test_mixed_scenarios_breakdown():
    sessions = (
        _one_skill([2, 2, 2], scenario="trade_in")
        + _one_skill([9, 9, 9], scenario="competitor_price")
    )
    # fix dates so they don't collide (same day indices) — shift the second batch
    for i, s in enumerate(sessions[3:], start=10):
        s["date"] = BASE + timedelta(days=i)
    rs = ps.rep_stats(sessions)
    assert set(rs["by_scenario"]) == {"trade_in", "competitor_price"}
    assert rs["by_scenario"]["trade_in"]["metrics"]["overall"]["level"] == 2.0
    assert rs["by_scenario"]["competitor_price"]["metrics"]["overall"]["level"] == 9.0
    assert rs["by_scenario"]["trade_in"]["count"] == 3


def test_difficulty_counts():
    sessions = [
        _session(0, {"overall": 5}, difficulty="easy"),
        _session(1, {"overall": 5}, difficulty="hard"),
        _session(2, {"overall": 5}, difficulty="hard"),
    ]
    assert ps.rep_stats(sessions)["difficulty_counts"] == {"easy": 1, "medium": 0, "hard": 2}


# ── team level ────────────────────────────────────────────────
def test_team_level_excludes_reps_without_a_level():
    assert ps.team_level([8.0, 6.0, None]) == 7.0
    assert ps.team_level([None, None]) is None
    assert ps.team_level([]) is None


def test_team_levels_across_reps():
    rep_a = ps.rep_stats(_one_skill([8, 8, 8]))          # overall level 8.0
    rep_b = ps.rep_stats(_one_skill([6, 6, 6]))          # overall level 6.0
    rep_c = ps.rep_stats(_one_skill([5, 5]))             # n=2 → no level, excluded
    tl = ps.team_levels([rep_a, rep_b, rep_c])
    assert tl["overall"] == 7.0  # mean(8,6); rep_c excluded


def test_n0_rep_is_empty():
    rs = ps.rep_stats([])
    assert rs["total"] == 0
    assert rs["overall_level"] is None
    assert rs["weakest_skill"] is None
    assert rs["by_scenario"] == {}
