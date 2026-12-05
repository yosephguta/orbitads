"""
Share-event notification hook (step 3).

`notify_share_event` is called once for every share view event that is actually
inserted (opened / watched), from POST /v/{token}/event. Today it is a NO-OP:
the extension polls GET /shares/events and shows a Chrome notification itself, and
we send NO email.

THIS IS THE PLUG-IN POINT for future server-pushed delivery — SMS (e.g. Twilio to
the rep's phone) or mobile app push. Add that here. Keep it best-effort and never
raise into the request path: the caller wraps this in try/except, but defensive
code here should also swallow its own errors so a notification failure never
affects event recording or the viewer's 204.
"""
from __future__ import annotations


async def notify_share_event(event) -> None:
    """No-op hook. `event` is the inserted VideoShareEvent row.

    Future: look up the share → owning rep, and send SMS / push with the
    customer name + vehicle + event_type. For now the extension poll handles
    user-facing notifications, so this does nothing.
    """
    return None
