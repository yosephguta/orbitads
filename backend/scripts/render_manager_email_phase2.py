"""
Phase 2 S3 — render the Monday manager report email to HTML files (NO send) so the
inventory freshness line + stale warning can be eyeballed for the TEST gate.
Run from backend/ with the dev python:  /usr/bin/python3 scripts/render_manager_email_phase2.py
"""
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services.weekly_report import (  # noqa: E402
    format_manager_report_email, render_inventory_section,
)

OUT = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "..", "..", "reports", "samples", "phase2-s3"))

manager = SimpleNamespace(full_name="JBA Manager", email="jba-manager@dealersorbit.com")
dealership = SimpleNamespace(dealership_name="JBA Kia Glen Burnie")
week_start = datetime(2026, 12, 22)


def staff():
    def s(gen, post, sold, rate):
        return {"total_generated": gen, "total_posted": post, "vehicles_sold": sold, "post_rate_pct": rate}
    return [
        {"user": SimpleNamespace(full_name="Alex Rep", email="alex@jba.com"), "stats": s(12, 10, 3, 83)},
        {"user": SimpleNamespace(full_name="Sam Rep", email="sam@jba.com"), "stats": s(8, 4, 1, 50)},
    ]


cases = {
    "manager-email-fresh.html": datetime.utcnow() - timedelta(days=1),      # updated yesterday
    "manager-email-stale.html": datetime.utcnow() - timedelta(days=5),      # 5 days → warning
    "manager-email-noinventory.html": None,                                 # never imported
}

for fname, updated_at in cases.items():
    inv_html = render_inventory_section(updated_at)
    html = format_manager_report_email(
        manager=manager, dealership=dealership, staff_stats=staff(),
        week_start=week_start, inventory_section_html=inv_html,
    )
    path = os.path.join(OUT, fname)
    with open(path, "w") as f:
        f.write(html)
    stale = "⚠️" in inv_html
    print(f"wrote {path}  (stale_warning={stale})")
