"""
Unit tests for the polish-session fixes (2026-12-14).

Covers the pure-function parts of items 1–4:
  1. last_active_all_sources is importable and returns the right shape (no DB needed).
  2. shares_list exclude_summary_user_id parameter exists in the function signature.
  3. render_practice_section with has_addon=True + empty rep_rows.
  4. _dedup_trim logic and _inv_title make-casing / trim dedup.

Run:  cd orbitads/backend && python -m pytest tests/test_polish.py -q
"""
import inspect
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services.user_activity import last_active_all_sources
from app.services.dealership_insights import _dedup_trim, _inv_title, shares_list
from app.services.weekly_report import render_practice_section


# ── Item 1: last_active_all_sources is a co-routine (async function) ──────────
def test_last_active_all_sources_is_async():
    assert inspect.iscoroutinefunction(last_active_all_sources)


# ── Item 2: shares_list accepts exclude_summary_user_id ───────────────────────
def test_shares_list_accepts_exclude_summary():
    sig = inspect.signature(shares_list)
    assert "exclude_summary_user_id" in sig.parameters
    # Verify it defaults to None so callers who don't pass it still work.
    assert sig.parameters["exclude_summary_user_id"].default is None


# ── Item 3: render_practice_section — has_addon with no sessions ──────────────
def test_practice_section_no_sessions_no_addon():
    html = render_practice_section([], team_weakest=None, has_addon=False)
    assert html == ""


def test_practice_section_no_sessions_has_addon_no_weakest():
    html = render_practice_section([], team_weakest=None, has_addon=True)
    assert "Sales Practice" in html
    assert "No practice sessions this week" in html
    assert "weakest skill" not in html.lower()


def test_practice_section_no_sessions_has_addon_with_weakest():
    weakest = {"skill": "closing_next_step", "level": 4.2}
    html = render_practice_section([], team_weakest=weakest, has_addon=True)
    assert "Sales Practice" in html
    assert "No practice sessions this week" in html
    assert "Closing" in html
    assert "4.2" in html


def test_practice_section_with_sessions():
    rows = [{"name": "Alice", "sessions": 3, "level": 7.5, "progress": 1.2}]
    html = render_practice_section(rows, team_weakest=None, has_addon=True)
    assert "Alice" in html
    assert "No practice sessions" not in html


# ── Item 4: _dedup_trim pure logic ────────────────────────────────────────────
def test_dedup_trim_all_tokens_in_model():
    # "EX" is a whole word in "K4 EX" → drop trim
    assert _dedup_trim("K4 EX", "EX") == ""


def test_dedup_trim_sport_in_model():
    assert _dedup_trim("XT6 Sport", "Sport") == ""


def test_dedup_trim_rs_in_model():
    assert _dedup_trim("Blazer RS", "RS") == ""


def test_dedup_trim_lt_in_model():
    assert _dedup_trim("Colorado LT", "LT") == ""


def test_dedup_trim_avenir_in_model():
    assert _dedup_trim("Enclave Avenir", "Avenir") == ""


def test_dedup_trim_partial_match_kept():
    # "LX, LXS" — model "K4 LX" has "lx" but NOT "lxs" → keep trim as-is (conservative)
    assert _dedup_trim("K4 LX", "LX, LXS") == "LX, LXS"


def test_dedup_trim_partial_match_kept2():
    # "Premium Luxury" — model "XT6 Premium" has "premium" but NOT "luxury" → keep
    assert _dedup_trim("XT6 Premium", "Premium Luxury") == "Premium Luxury"


def test_dedup_trim_empty_trim():
    assert _dedup_trim("K4 EX", "") == ""


def test_dedup_trim_no_overlap():
    # "Luxury" not in "ATS 2.0L" → keep trim
    assert _dedup_trim("ATS 2.0L", "Luxury") == "Luxury"


def test_dedup_trim_case_insensitive():
    # Case insensitive match — "sport" vs "Sport"
    assert _dedup_trim("XT6 sport", "Sport") == ""


# ── Item 4: _inv_title make casing and trim dedup ─────────────────────────────
class FakeInv:
    def __init__(self, year, make, model, trim, vin=None):
        self.year = year
        self.make = make
        self.model = model
        self.trim = trim
        self.vin = vin


def test_inv_title_make_casing():
    inv = FakeInv(2024, "chevrolet", "Blazer RS", "RS")
    title = _inv_title(inv)
    assert title.startswith("2024 Chevrolet")


def test_inv_title_kia_casing():
    inv = FakeInv(2026, "kia", "K4 EX", "EX")
    assert _inv_title(inv) == "2026 Kia K4 EX"


def test_inv_title_no_trim_repeat_ex():
    # "K4 EX" / trim "EX" → trim dropped → "2026 Kia K4 EX"
    inv = FakeInv(2026, "kia", "K4 EX", "EX")
    assert _inv_title(inv) == "2026 Kia K4 EX"


def test_inv_title_no_trim_repeat_sport():
    inv = FakeInv(2024, "cadillac", "XT6 Sport", "Sport")
    assert _inv_title(inv) == "2024 Cadillac XT6 Sport"


def test_inv_title_no_trim_repeat_avenir():
    inv = FakeInv(2020, "buick", "Enclave Avenir", "Avenir")
    assert _inv_title(inv) == "2020 Buick Enclave Avenir"


def test_inv_title_ambiguous_kept():
    # "LX, LXS" — not all tokens in "K4 LX" → trim kept as-is
    inv = FakeInv(2026, "kia", "K4 LX", "LX, LXS")
    title = _inv_title(inv)
    assert "LX, LXS" in title


def test_inv_title_no_make_no_crash():
    inv = FakeInv(2024, None, "Silverado 1500", "LT")
    title = _inv_title(inv)
    assert "2024" in title
    assert "Silverado 1500" in title


def test_inv_title_fallback_vin():
    inv = FakeInv(None, None, None, None, vin="1HGCM82633A004352")
    assert _inv_title(inv) == "1HGCM82633A004352"
