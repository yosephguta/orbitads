"""
Expo push-receipts recheck cron (app phase 3).

`send_push` checks receipts immediately, but a receipt often isn't ready that fast.
Each "ok" ticket is persisted to `push_receipts`; this job re-polls Expo's
getReceipts for the still-pending ones and disables any token Expo now reports as
`DeviceNotRegistered` (reusing `push._disable_token`). Expo keeps receipts ~24 h, so
rows older than that are dropped unchecked.

Run every 15 minutes by cron (installed with a log redirect by
scripts/prod_deploy_app_p3.sh). Safe no-op when EXPO_ACCESS_TOKEN is unset or there
are no pending receipts. Opens its own DB session; never raises out of `main`.

Usage (run from ~/orbitads/backend):
    /home/ubuntu/orbitads/venv/bin/python -m app.services.push_receipts
"""
from datetime import datetime, timedelta
from typing import List

import httpx
import sqlalchemy as sa
from sqlmodel import select

from app.core.config import get_settings
from app.models.push_receipt import PushReceipt
from app.services.push import EXPO_RECEIPTS_URL, _chunk, _disable_token

# Receipts aren't ready instantly; skip ones younger than this so we don't just repeat
# send_push's immediate (failed) check. Expo retains receipts ~24h; drop older ones.
MIN_AGE_SECONDS = 60
MAX_AGE_HOURS = 24


async def recheck_pending_receipts() -> dict:
    """Re-poll pending receipts, disable dead tokens, resolve/drop rows. Returns a
    small summary dict."""
    settings = get_settings()
    result = {"pending": 0, "checked": 0, "disabled": 0, "dropped_old": 0}

    from app.core.database import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        now = datetime.utcnow()

        # Drop rows too old to still have a receipt on Expo's side.
        old_cutoff = now - timedelta(hours=MAX_AGE_HOURS)
        del_res = await session.exec(
            sa.delete(PushReceipt).where(
                PushReceipt.checked_at.is_(None),
                PushReceipt.created_at < old_cutoff,
            )
        )
        result["dropped_old"] = del_res.rowcount or 0

        # Pending = unresolved, old enough to have a receipt, not yet aged out.
        young_cutoff = now - timedelta(seconds=MIN_AGE_SECONDS)
        rows = (
            await session.exec(
                select(PushReceipt).where(
                    PushReceipt.checked_at.is_(None),
                    PushReceipt.created_at <= young_cutoff,
                )
            )
        ).all()
        result["pending"] = len(rows)
        if not rows:
            await session.commit()
            print(f"[push_receipts] {result} (as of {now.isoformat()}Z)")
            return result

        if not settings.expo_access_token:
            print("[push_receipts] EXPO_ACCESS_TOKEN not set — skipping recheck")
            await session.commit()
            print(f"[push_receipts] {result} (as of {now.isoformat()}Z)")
            return result

        owner = {r.ticket_id: r.expo_push_token for r in rows}
        ids: List[str] = [r.ticket_id for r in rows]
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Accept-Encoding": "gzip, deflate",
            "Authorization": f"Bearer {settings.expo_access_token}",
        }

        resolved: set = set()
        async with httpx.AsyncClient(timeout=20) as client:
            for id_batch in _chunk(ids, 1000):
                try:
                    r = await client.post(
                        EXPO_RECEIPTS_URL, headers=headers, json={"ids": id_batch}
                    )
                    rec = r.json().get("data", {}) if r.is_success else {}
                except Exception as e:  # noqa: BLE001
                    print(f"[push_receipts] getReceipts failed: {e}")
                    continue
                for tid, receipt in (rec or {}).items():
                    resolved.add(tid)
                    if receipt.get("status") == "error":
                        err = (receipt.get("details") or {}).get("error")
                        if err == "DeviceNotRegistered":
                            tok = owner.get(tid)
                            if tok:
                                await _disable_token(session, tok)
                                result["disabled"] += 1

        if resolved:
            await session.exec(
                sa.update(PushReceipt)
                .where(PushReceipt.ticket_id.in_(list(resolved)))
                .values(checked_at=now)
            )
            result["checked"] = len(resolved)
        await session.commit()

    print(f"[push_receipts] {result} (as of {now.isoformat()}Z)")
    return result


async def main() -> None:
    try:
        await recheck_pending_receipts()
    except Exception as e:  # noqa: BLE001 — a cron run must never crash loudly
        print(f"[push_receipts] recheck failed: {e}")


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
