"""
Practice score math (step A) — PURE functions, no DB, unit-testable.

The one place the practice level/progress/trend rules live, so the manager dashboard,
the admin dashboard, and the Monday email can't compute them differently. The DB layer
(`app/services/dealership_insights.py`) loads sessions and hands lists of plain dicts in
here; the phone app (next step) can reuse these functions the same way.

A "session dict" is:
    {
        "date":       datetime (naive UTC) — ordering key (ended_at, else started_at),
        "scenario":   str,
        "difficulty": str,   # easy | medium | hard
        "scores":     {skill: float|None, ..., "overall": float|None},
    }
Only VALID sessions should be passed in (counted + completed + has scores_json) — the
caller filters; these functions just process whatever list they get.

Rules (from planning/2026-12-10-stepA-instructions.md "Practice score math"):
  For each metric, take the rep's NON-NULL values in time order. Let n = that count.
  A null skill is skipped for that skill only.
  - Level:    mean of the last min(5, n) values. If n < 3 → None ("Not enough sessions").
  - Progress: k = min(5, floor(n/2)); mean(last k) − mean(first k). Only when n ≥ 4, else None.
  - Trend:    the full list of {date, value, difficulty, scenario}.
  - Per scenario: the same, filtered by scenario, plus counts by difficulty.
  - Team level per skill: mean of the reps' LEVELS (reps without a level excluded) —
    NOT a mean of raw sessions.
  - Weakest skill: the rep's lowest skill level among the 5 skills that have a level.
Difficulty never changes the numbers. Everything rounded to 1 decimal.

NOTE (Python 3.9): Optional[...]/List[...]/Dict[...] only — never `X | None` (CLAUDE.md #46).
"""
from typing import Dict, List, Optional

# The 5 scored skills (keys inside scores_json), in display order, + overall.
SKILLS = [
    "rapport_discovery",
    "product_knowledge_value",
    "objection_handling",
    "payment_conversation",
    "closing_next_step",
]
METRICS = SKILLS + ["overall"]

DIFFICULTIES = ["easy", "medium", "hard"]


def _mean(xs: List[float]) -> float:
    return sum(xs) / len(xs)


def _r1(x: Optional[float]) -> Optional[float]:
    return round(x, 1) if x is not None else None


def level_from_values(values: List[float]) -> Optional[float]:
    """Mean of the last min(5, n) values; None if fewer than 3 values."""
    n = len(values)
    if n < 3:
        return None
    k = min(5, n)
    return _r1(_mean(values[-k:]))


def progress_from_values(values: List[float]) -> Optional[float]:
    """mean(last k) − mean(first k), k = min(5, floor(n/2)); None if fewer than 4 values."""
    n = len(values)
    if n < 4:
        return None
    k = min(5, n // 2)
    return _r1(_mean(values[-k:]) - _mean(values[:k]))


def _sorted(sessions: List[dict]) -> List[dict]:
    """Sessions in time order (stable for equal dates). Sessions with no date sort first."""
    from datetime import datetime
    return sorted(sessions, key=lambda s: s.get("date") or datetime.min)


def metric_series(sessions: List[dict], metric: str) -> List[dict]:
    """Non-null values of `metric` in time order: [{date, value, difficulty, scenario}]."""
    out = []
    for s in _sorted(sessions):
        v = (s.get("scores") or {}).get(metric)
        if v is None:
            continue
        out.append({
            "date": s.get("date"),
            "value": float(v),
            "difficulty": s.get("difficulty"),
            "scenario": s.get("scenario"),
        })
    return out


def metric_stats(sessions: List[dict], metric: str) -> dict:
    """{n, level, progress, trend} for one metric over the given sessions."""
    series = metric_series(sessions, metric)
    values = [p["value"] for p in series]
    return {
        "n": len(values),
        "level": level_from_values(values),
        "progress": progress_from_values(values),
        "trend": series,
    }


def difficulty_counts(sessions: List[dict]) -> Dict[str, int]:
    """Counts by difficulty (easy/medium/hard always present; unknowns added as-seen)."""
    out = {d: 0 for d in DIFFICULTIES}
    for s in sessions:
        d = s.get("difficulty")
        if not d:
            continue
        out[d] = out.get(d, 0) + 1
    return out


def rep_stats(sessions: List[dict]) -> dict:
    """
    Full practice picture for one rep from their VALID sessions (full history — levels
    and progress always use full history, never a time window).
    """
    per_metric = {m: metric_stats(sessions, m) for m in METRICS}

    # Weakest skill = lowest LEVEL among the 5 skills that have a level (overall excluded).
    leveled = {m: per_metric[m]["level"] for m in SKILLS if per_metric[m]["level"] is not None}
    weakest = None
    if leveled:
        wk = min(leveled, key=lambda k: leveled[k])
        weakest = {"skill": wk, "level": leveled[wk]}

    # Per scenario: same metric stats filtered to the scenario + difficulty counts.
    by_scenario = {}
    for sc in sorted({s.get("scenario") for s in sessions if s.get("scenario")}):
        sc_sessions = [s for s in sessions if s.get("scenario") == sc]
        by_scenario[sc] = {
            "count": len(sc_sessions),
            "metrics": {m: metric_stats(sc_sessions, m) for m in METRICS},
            "difficulty_counts": difficulty_counts(sc_sessions),
        }

    return {
        "total": len(sessions),
        "metrics": per_metric,
        "overall_level": per_metric["overall"]["level"],
        "overall_progress": per_metric["overall"]["progress"],
        "weakest_skill": weakest,
        "difficulty_counts": difficulty_counts(sessions),
        "by_scenario": by_scenario,
    }


def team_level(rep_levels: List[Optional[float]]) -> Optional[float]:
    """Mean of rep levels for one skill; reps without a level excluded. None if none."""
    vals = [lvl for lvl in rep_levels if lvl is not None]
    if not vals:
        return None
    return _r1(_mean(vals))


def team_levels(reps_stats: List[dict]) -> Dict[str, Optional[float]]:
    """
    {metric: team_level} across reps. reps_stats = list of rep_stats() dicts.
    Each metric's team level is the mean of that metric's rep LEVELS (not raw sessions).
    """
    out = {}
    for m in METRICS:
        out[m] = team_level([rs["metrics"][m]["level"] for rs in reps_stats])
    return out
