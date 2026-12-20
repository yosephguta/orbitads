"""
Expo push sending service (mobile app, phase 1).

`send_push(user_ids, title, body, data)` resolves each user's registered devices
(`push_devices`, non-disabled), sends through the Expo push API in batches of 100,
reads the tickets, and disables any token Expo reports as `DeviceNotRegistered`
(from the ticket, and best-effort from the receipt). It NEVER raises into the
caller — it opens its own DB session and swallows its own errors.

This phase only BUILDS the service. Share events are wired to it in phase 3 (the
`notify_share_event` hook in app/services/share_notify.py). The admin test-push
endpoint exercises it end to end.

Expo docs (Dec 2026):
  send:     POST https://exp.host/--/api/v2/push/send       (≤100 messages/request)
  receipts: POST https://exp.host/--/api/v2/push/getReceipts (≤1000 ids/request)
  Auth: Bearer <EXPO_ACCESS_TOKEN> when enhanced security for push is enabled.
  DeviceNotRegistered (ticket or receipt details.error) → stop sending to that token.

NOTE (Python 3.9): Optional[...]/List[...]/Dict[...] — never `X | None` (#46).
"""
from datetime import datetime
from typing import Dict, List, Optional

import httpx
from sqlmodel import select

from app.core.config import get_settings
from app.models.push_device import PushDevice
from app.services.analytics import record_api_usage

EXPO_SEND_URL = "https://exp.host/--/api/v2/push/send"
EXPO_RECEIPTS_URL = "https://exp.host/--/api/v2/push/getReceipts"
BATCH_SIZE = 100


def _chunk(items: List, size: int) -> List[List]:
    return [items[i:i + size] for i in range(0, len(items), size)]


async def _disable_token(session, token: str) -> None:
    row = (await session.exec(
        select(PushDevice).where(PushDevice.expo_push_token == token)
    )).first()
    if row and row.disabled_at is None:
        row.disabled_at = datetime.utcnow()
        session.add(row)
        await session.commit()
        print(f"[push] disabled DeviceNotRegistered token …{token[-8:]}")


async def disable_push_token(session, token: str) -> None:
    """Public helper: disable a token by value within the caller's session (used by
    /auth/logout). No-op if the token is empty / unknown / already disabled."""
    if token:
        await _disable_token(session, token)


async def send_push(
    user_ids: List[int],
    title: str,
    body: str,
    data: Optional[dict] = None,
) -> List[dict]:
    """
    Send a push to every non-disabled device belonging to `user_ids`.

    Returns a per-device result list:
      [{expo_push_token, platform, user_id, status: 'ok'|'error'|'skipped',
        ticket_id?, error?}]
    `status='skipped'` means no Expo access token is configured (nothing was sent).
    Never raises.
    """
    results: List[dict] = []
    if not user_ids:
        return results

    settings = get_settings()

    try:
        from app.core.database import AsyncSessionLocal
        async with AsyncSessionLocal() as session:
            devices = (await session.exec(
                select(PushDevice).where(
                    PushDevice.user_id.in_(list(set(user_ids))),
                    PushDevice.disabled_at.is_(None),
                )
            )).all()
            if not devices:
                return results

            # Optional access token — if missing, log and skip (never crash / never
            # send). Prod runs fine without it until Expo is set up (S3).
            if not settings.expo_access_token:
                print("[push] EXPO_ACCESS_TOKEN not set — skipping push send")
                return [
                    {"expo_push_token": d.expo_push_token, "platform": d.platform,
                     "user_id": d.user_id, "status": "skipped",
                     "error": "EXPO_ACCESS_TOKEN not configured"}
                    for d in devices
                ]

            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Accept-Encoding": "gzip, deflate",
                "Authorization": f"Bearer {settings.expo_access_token}",
            }

            # token → device (for mapping tickets back + disabling), and the ordered
            # list we send (ticket order mirrors message order within a batch).
            by_token: Dict[str, PushDevice] = {d.expo_push_token: d for d in devices}
            ordered_tokens = list(by_token.keys())

            ticket_ids_ok: List[str] = []           # ok tickets → receipts check
            ticket_owner: Dict[str, str] = {}       # ticket_id → token

            async with httpx.AsyncClient(timeout=20) as client:
                for batch in _chunk(ordered_tokens, BATCH_SIZE):
                    messages = [
                        {"to": tok, "title": title, "body": body,
                         "sound": "default", "data": data or {}}
                        for tok in batch
                    ]
                    try:
                        resp = await client.post(EXPO_SEND_URL, headers=headers, json=messages)
                        payload = resp.json()
                    except Exception as e:  # network / decode — mark the whole batch errored
                        for tok in batch:
                            d = by_token[tok]
                            results.append({"expo_push_token": tok, "platform": d.platform,
                                            "user_id": d.user_id, "status": "error",
                                            "error": f"send failed: {e}"})
                        continue

                    tickets = payload.get("data", []) if isinstance(payload, dict) else []
                    for tok, ticket in zip(batch, tickets):
                        d = by_token[tok]
                        status = ticket.get("status")
                        if status == "ok":
                            tid = ticket.get("id")
                            if tid:
                                ticket_ids_ok.append(tid)
                                ticket_owner[tid] = tok
                            results.append({"expo_push_token": tok, "platform": d.platform,
                                            "user_id": d.user_id, "status": "ok",
                                            "ticket_id": tid})
                        else:
                            err = (ticket.get("details") or {}).get("error") or ticket.get("message")
                            if err == "DeviceNotRegistered":
                                await _disable_token(session, tok)
                            results.append({"expo_push_token": tok, "platform": d.platform,
                                            "user_id": d.user_id, "status": "error",
                                            "error": err or "unknown"})

                    # Mark the last_seen for every device we just attempted.
                    now = datetime.utcnow()
                    for tok in batch:
                        by_token[tok].last_seen_at = now
                        session.add(by_token[tok])
                    await session.commit()

                # Best-effort receipt check (immediate). Receipts may not be ready
                # yet — missing ids are simply ignored; any DeviceNotRegistered that
                # IS back gets its token disabled now. A later phase-3 cron can re-run
                # getReceipts using the same handling for the slow cases.
                if ticket_ids_ok:
                    try:
                        for id_batch in _chunk(ticket_ids_ok, 1000):
                            r = await client.post(EXPO_RECEIPTS_URL, headers=headers,
                                                  json={"ids": id_batch})
                            rec = r.json().get("data", {}) if r.is_success else {}
                            for tid, receipt in (rec or {}).items():
                                if receipt.get("status") == "error":
                                    err = (receipt.get("details") or {}).get("error")
                                    if err == "DeviceNotRegistered":
                                        tok = ticket_owner.get(tid)
                                        if tok:
                                            await _disable_token(session, tok)
                    except Exception as e:  # noqa: BLE001
                        print(f"[push] receipt check failed: {e}")

            # Log usage so pushes show in the admin Costs panel ($0 — no per-unit
            # price; raw counts only). Fire-and-forget; never raises.
            await record_api_usage(call_type="push", quantity=len(results))

    except Exception as e:  # noqa: BLE001 — never raise into the caller
        print(f"[push] send_push failed: {e}")

    return results
