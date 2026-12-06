"""
Public share page + event endpoints (step 3).

Mounted at ROOT (not /api/v1):
  GET  /v/{token}          server-rendered HTML share page (or expired/404)
  POST /v/{token}/event    record an 'opened' / 'watched' view event (always 204)

Rate-limited with slowapi. Per bugs #70/#71 this file:
  - does NOT use `from __future__ import annotations`
  - uses `session: AsyncSession = Depends(get_session)` (not Annotated) on limited routes
  - every limited route takes `request: Request`
"""
import hashlib
import html
import ipaddress
import json
import re
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import get_settings
from app.core.database import get_session
from app.core.rate_limit import limiter
from app.models.dealership import Dealership
from app.models.job import Job
from app.models.user import User
from app.models.video_share import VideoShare, VideoShareEvent
from app.services.s3 import create_presigned_download_url
from app.services.share_notify import notify_share_event
# Reuse the exact expiry + title helpers from the authenticated router.
from app.api.routes.shares import _video_expired, _vehicle_title

router = APIRouter(tags=["shares-public"])

VIDEO_PAGE_URL_TTL = 7200   # ~2h presign for the <video> src

# Known link-preview crawlers / generic bots whose event POSTs we ignore.
_BOT_UAS = (
    "facebookexternalhit", "facebot", "twitterbot", "slackbot", "whatsapp",
    "telegrambot", "discordbot", "linkedinbot", "googlebot", "bingbot",
    "applebot", "bot", "crawler", "spider", "preview",
)


class EventIn(BaseModel):
    type: str
    viewer_id: str = ""


def _is_bot(ua: str) -> bool:
    low = (ua or "").lower()
    return any(b in low for b in _BOT_UAS)


def client_ip(request: Request) -> str:
    """
    Best-effort real visitor IP for the /v/* routes.

    These requests are proxied by Netlify (dealersorbit.com/v/* → the backend), so
    both `request.client.host` AND `x-forwarded-for` are Netlify EDGE IPs, not the
    visitor (confirmed in prod: visitor 50.235.192.178 was logged as 184.194.35.12
    / 184.195.1.66). Netlify only guarantees the true client IP in the
    `x-nf-client-connection-ip` header. Use it when present and a valid IP; else
    fall back to the remote address.

    A spoofed `x-nf-client-connection-ip` on a DIRECT (non-Netlify) hit to the API
    can only dodge a rate limit — acceptable (DECISIONS.md "Share-page visitor IP").
    Used both as the slowapi key_func for /v/* and for the event ip_hash.
    """
    hdr = request.headers.get("x-nf-client-connection-ip")
    if hdr:
        candidate = hdr.strip()
        try:
            ipaddress.ip_address(candidate)
            return candidate
        except ValueError:
            pass  # garbage header → fall through to the remote address
    return request.client.host if request.client else "0.0.0.0"


async def _dealership_name(user: Optional[User], session: AsyncSession) -> str:
    if not user:
        return ""
    if user.dealership_id:
        d = await session.get(Dealership, user.dealership_id)
        if d and d.dealership_name:
            return d.dealership_name
    return (user.dealership_name or "").strip()


def _first_photo(job: Optional[Job]) -> str:
    try:
        arr = json.loads(job.car_photo_urls) if job and job.car_photo_urls else []
        return arr[0] if arr else ""
    except Exception:
        return ""


# ── GET /v/{token} ────────────────────────────────────────────
@router.get("/v/{token}", response_class=HTMLResponse)
@limiter.limit("60/minute", key_func=client_ip)
async def view_share(
    request: Request,
    token: str,
    session: AsyncSession = Depends(get_session),
    preview: int = 0,
):
    share = (
        await session.exec(select(VideoShare).where(VideoShare.token == token))
    ).first()
    if not share:
        return HTMLResponse(_render_unknown(), status_code=status.HTTP_404_NOT_FOUND)

    job = await session.get(Job, share.job_id)
    user = await session.get(User, share.user_id)
    dealership = await _dealership_name(user, session)
    rep_full = (user.full_name or "").strip() if user else ""
    rep_first = ((user.first_name if user else "") or (rep_full.split()[0] if rep_full else "")).strip()
    phone = (user.phone_number or "").strip() if user else ""
    listing_url = job.listing_url if job else None

    now = datetime.utcnow()
    revoked = share.revoked_at is not None
    expired = share.expires_at.replace(tzinfo=None) < now
    gone = (job is None) or (not job.final_video_s3_key) or _video_expired(job)

    if revoked:
        return HTMLResponse(
            _render_expired(dealership, rep_full, phone, listing_url),
            status_code=status.HTTP_410_GONE,
        )
    if expired or gone:
        return HTMLResponse(
            _render_expired(dealership, rep_full, phone, listing_url),
            status_code=status.HTTP_200_OK,
        )

    video_url = create_presigned_download_url(job.final_video_s3_key, expires_in=VIDEO_PAGE_URL_TTL)
    return HTMLResponse(
        _render_valid(
            title=_vehicle_title(job),
            rep_first=rep_first,
            rep_full=rep_full,
            dealership=dealership,
            phone=phone,
            price=(job.price or "").strip(),
            listing_url=listing_url,
            video_url=video_url,
            og_image=_first_photo(job),
            token=token,
            preview=bool(preview),
        ),
        status_code=status.HTTP_200_OK,
    )


# ── POST /v/{token}/event ─────────────────────────────────────
@router.post("/v/{token}/event", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("60/minute", key_func=client_ip)
async def post_event(
    request: Request,
    token: str,
    payload: EventIn,
    session: AsyncSession = Depends(get_session),
):
    """Record a view event. Always returns 204 (never leaks token validity)."""
    try:
        et = payload.type
        if et not in ("opened", "watched"):
            return Response(status_code=status.HTTP_204_NO_CONTENT)

        ua = request.headers.get("user-agent") or ""
        if _is_bot(ua):
            return Response(status_code=status.HTTP_204_NO_CONTENT)

        share = (
            await session.exec(select(VideoShare).where(VideoShare.token == token))
        ).first()
        now = datetime.utcnow()
        if (
            share is None
            or share.revoked_at is not None
            or share.expires_at.replace(tzinfo=None) < now
        ):
            return Response(status_code=status.HTTP_204_NO_CONTENT)

        viewer = (payload.viewer_id or "")[:40]

        # Dedupe: same share + viewer + type within 10 minutes (reload guard).
        ten_min_ago = now - timedelta(minutes=10)
        dup = (
            await session.exec(
                select(VideoShareEvent)
                .where(
                    VideoShareEvent.share_id == share.id,
                    VideoShareEvent.viewer_id == viewer,
                    VideoShareEvent.event_type == et,
                    VideoShareEvent.created_at >= ten_min_ago,
                )
                .limit(1)
            )
        ).first()
        if dup:
            return Response(status_code=status.HTTP_204_NO_CONTENT)

        ip_hash = hashlib.sha256(
            (client_ip(request) + get_settings().secret_key).encode("utf-8")
        ).hexdigest()
        ev = VideoShareEvent(
            share_id=share.id,
            event_type=et,
            viewer_id=viewer,
            created_at=now,
            user_agent=ua[:200],
            ip_hash=ip_hash,
        )
        session.add(ev)
        share.last_event_at = now
        session.add(share)
        await session.commit()
        await session.refresh(ev)

        try:
            await notify_share_event(ev)
        except Exception as e:
            print(f"[shares] notify_share_event failed: {e}")
    except Exception as e:
        print(f"[shares] post_event error: {e}")

    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ── HTML templates (inline CSS, mobile-first) ─────────────────
_BASE_CSS = """
*{box-sizing:border-box}
body{margin:0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;
background:#0f172a;color:#e2e8f0;line-height:1.5;-webkit-font-smoothing:antialiased}
.wrap{max-width:560px;margin:0 auto;padding:20px 16px 48px}
.card{background:#1e293b;border-radius:16px;overflow:hidden;box-shadow:0 10px 30px rgba(0,0,0,.35)}
.pad{padding:18px 18px 22px}
h1{font-size:1.35rem;margin:0 0 4px;color:#fff;line-height:1.25}
.sub{margin:0 0 14px;color:#94a3b8;font-size:.95rem}
/* width:auto + max-height so a vertical 9:16 video is capped (never taller than
   the viewport-minus-bar) and a horizontal 16:9 one fills the width — both centered,
   never stretched. */
video{width:auto;max-width:100%;max-height:72vh;object-fit:contain;margin:0 auto;display:block;background:#000;border:0}
.price{font-size:1.35rem;font-weight:700;color:#34d399;margin:14px 0 4px}
.actions{display:flex;flex-wrap:wrap;gap:10px;margin-top:16px}
.btn{flex:1 1 44%;text-align:center;text-decoration:none;padding:13px 14px;border-radius:12px;font-weight:600;
background:#3b82f6;color:#fff;font-size:1rem}
.btn:active{opacity:.85}
.btn.ghost{background:transparent;border:1px solid #475569;color:#e2e8f0;flex-basis:100%}
.foot{margin:20px 0 0;text-align:center;color:#64748b;font-size:.85rem}
.msg{padding:40px 24px;text-align:center}
.msg h1{font-size:1.25rem}
.msg p{color:#94a3b8}
/* Sticky contact bar — always visible at the bottom of the screen (valid page). */
.cta-bar{position:fixed;left:0;right:0;bottom:0;z-index:50;max-width:560px;margin:0 auto;
background:#111c30;border-top:1px solid #334155;box-shadow:0 -6px 20px rgba(0,0,0,.4);
padding:8px 12px calc(8px + env(safe-area-inset-bottom,0px));
display:flex;flex-direction:column;gap:6px}
.cta-bar .row{display:flex;gap:8px}
.cta-btn{flex:1;text-align:center;text-decoration:none;padding:10px 12px;border-radius:10px;
font-weight:700;font-size:.92rem;background:#3b82f6;color:#fff}
.cta-btn:active{opacity:.85}
.cta-btn.ghost{background:transparent;border:1px solid #475569;color:#e2e8f0}
.has-cta .wrap{padding-bottom:140px}
"""


def _esc(s) -> str:
    return html.escape(str(s or ""), quote=True)


def _tel(phone: str) -> str:
    return re.sub(r"[^\d+]", "", phone or "")


def _render_valid(title, rep_first, rep_full, dealership, phone, price,
                  listing_url, video_url, og_image, token, preview) -> str:
    t = _esc(title)
    rf = _esc(rep_first) or "your salesperson"
    deal = _esc(dealership)
    head_title = f"{t} — from {rf}" + (f" at {deal}" if deal else "")
    desc_parts = []
    if price:
        desc_parts.append(_esc(price))
    desc_parts.append(f"Watch the video and reach {rf}" + (f" at {deal}" if deal else "") + ".")
    desc = " · ".join(desc_parts)

    og_img = f'<meta property="og:image" content="{_esc(og_image)}">\n<meta name="twitter:image" content="{_esc(og_image)}">' if og_image else ""

    price_block = f'<p class="price">{_esc(price)}</p>' if price else ""

    # Compact sticky contact bar pinned to the bottom of the screen — always visible,
    # even when a vertical 9:16 video fills the viewport (no scrolling needed).
    tel = _tel(phone)
    rows = []
    if tel:
        rows.append(
            f'<div class="row">'
            f'<a class="cta-btn" href="tel:{_esc(tel)}">📞 Call</a>'
            f'<a class="cta-btn" href="sms:{_esc(tel)}">💬 Text</a>'
            f'</div>'
        )
    if listing_url:
        rows.append(
            f'<div class="row">'
            f'<a class="cta-btn ghost" href="{_esc(listing_url)}" target="_blank" rel="noopener">View this vehicle</a>'
            f'</div>'
        )
    cta_bar = f'<div class="cta-bar">{"".join(rows)}</div>' if rows else ""
    body_class = ' class="has-cta"' if rows else ""

    sub = f"A quick video from {rf}" + (f" at {deal}" if deal else "")

    script = _tracking_script(token, preview)

    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{head_title}</title>
<meta property="og:type" content="video.other">
<meta property="og:title" content="{head_title}">
<meta property="og:description" content="{desc}">
{og_img}
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{head_title}">
<meta name="twitter:description" content="{desc}">
<style>{_BASE_CSS}</style>
</head><body{body_class}>
<div class="wrap"><div class="card">
<video id="v" controls playsinline autoplay preload="auto" src="{_esc(video_url)}"></video>
<div class="pad">
<h1>{t}</h1>
<p class="sub">{sub}</p>
{price_block}
<p class="foot">{deal}</p>
</div></div></div>
{cta_bar}
{script}
</body></html>"""


def _tracking_script(token, preview) -> str:
    return f"""<script>
(function(){{
  var PREVIEW={('true' if preview else 'false')};
  var TOKEN={json.dumps(token)};
  function viewerId(){{
    try{{var k='do_vid';var v=localStorage.getItem(k);
      if(!v){{v=Date.now().toString(36)+Math.random().toString(36).slice(2,10);localStorage.setItem(k,v);}}
      return v;}}catch(e){{if(!window.__vid)window.__vid='m'+Math.random().toString(36).slice(2,12);return window.__vid;}}
  }}
  function send(type){{
    if(PREVIEW)return;
    try{{
      var body=JSON.stringify({{type:type,viewer_id:viewerId()}});
      var url='/v/'+TOKEN+'/event';
      if(navigator.sendBeacon){{navigator.sendBeacon(url,new Blob([body],{{type:'application/json'}}));}}
      else{{fetch(url,{{method:'POST',headers:{{'Content-Type':'application/json'}},body:body,keepalive:true}});}}
    }}catch(e){{}}
  }}
  document.addEventListener('DOMContentLoaded',function(){{send('opened');}});
  var v=document.getElementById('v');var watched=false;
  if(v){{
    // Play on open (like View Ad): try with sound; if the browser blocks autoplay,
    // fall back to muted so the video still starts moving. The viewer can unmute
    // with the controls. preload='auto' so it's ready to start.
    var tryPlay=function(){{ var p=v.play(); if(p&&p.catch){{p.catch(function(){{ v.muted=true; var p2=v.play(); if(p2&&p2.catch)p2.catch(function(){{}}); }});}} }};
    v.addEventListener('loadedmetadata',tryPlay);
    tryPlay();
    v.addEventListener('timeupdate',function(){{if(!watched&&v.currentTime>=3){{watched=true;send('watched');}}}});
  }}
}})();
</script>"""


def _render_expired(dealership, rep_full, phone, listing_url) -> str:
    deal = _esc(dealership)
    rep = _esc(rep_full)
    tel = _tel(phone)
    contact = ""
    if tel:
        contact = (f'<div class="actions">'
                   f'<a class="btn" href="tel:{_esc(tel)}">📞 Call{(" " + rep) if rep else ""}</a>'
                   f'<a class="btn" href="sms:{_esc(tel)}">💬 Text{(" " + rep) if rep else ""}</a>'
                   f'</div>')
    listing = (f'<div class="actions"><a class="btn ghost" href="{_esc(listing_url)}" target="_blank" rel="noopener">View this vehicle</a></div>'
               if listing_url else "")
    who = (f"{rep}" + (f" at {deal}" if deal else "")) if rep else (deal or "the dealership")
    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>This video link has expired</title>
<style>{_BASE_CSS}</style>
</head><body>
<div class="wrap"><div class="card"><div class="msg">
<h1>This video link has expired</h1>
<p>Reach out to {who} and they'll be happy to send you an up-to-date link.</p>
{contact}
{listing}
<p class="foot">{deal}</p>
</div></div></div>
</body></html>"""


def _render_unknown() -> str:
    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Link not found</title>
<style>{_BASE_CSS}</style>
</head><body>
<div class="wrap"><div class="card"><div class="msg">
<h1>Link not found</h1>
<p>This video link doesn't exist or is no longer available.</p>
</div></div></div>
</body></html>"""
