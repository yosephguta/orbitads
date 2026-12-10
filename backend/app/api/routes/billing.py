import json
from datetime import datetime

import stripe
from typing import Annotated, Optional
from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException, Request, Header
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import get_settings
from app.core.database import get_session
from app.core.security import get_current_user
from app.core.rate_limit import limiter
from app.models.dealership import Dealership
from app.models.user import User
from app.services.entitlement import resolve_entitlement

settings = get_settings()
stripe.api_key = settings.stripe_secret_key

router = APIRouter(prefix="/billing", tags=["billing"])

# ── Price map ─────────────────────────────────────────────────
PRICE_MAP = {
    "pro":        settings.stripe_price_pro,
    "elite":      settings.stripe_price_elite,
    "dealership": settings.stripe_price_dealership,
}
# Reverse: Stripe price id -> plan name. Lets webhooks resolve the current plan
# from a subscription (e.g. after a Customer Portal plan switch).
PRICE_TO_PLAN = {v: k for k, v in PRICE_MAP.items() if v}


def _plan_from_subscription(subscription: dict):
    """Return 'pro'|'elite'|'dealership' from a Stripe subscription's active price, or None."""
    try:
        price_id = subscription["items"]["data"][0]["price"]["id"]
    except (KeyError, IndexError, TypeError):
        return None
    return PRICE_TO_PLAN.get(price_id)


# ── Practice add-on checkout (step 4; dashboard return_to added step A) ────────
class PracticeCheckoutBody(BaseModel):
    # Optional. "dashboard" → return to the manager dashboard Practice page after
    # checkout (used by the dashboard add-on button, step A). Any other value / omitted
    # → the original website return URLs, so the LIVE extension keeps working unchanged.
    return_to: Optional[str] = None


def _practice_checkout_urls(return_to: Optional[str]) -> tuple:
    """(success_url, cancel_url) for the Practice add-on checkout.

    return_to == 'dashboard' → the manager dashboard Practice page (prod host, or
    localhost:5173 in dev — same environment switch the rest of the app uses,
    settings.environment). Otherwise the unchanged website URLs (default behavior)."""
    if return_to == "dashboard":
        base = (
            "https://dashboard.dealersorbit.com"
            if settings.environment == "production"
            else "http://localhost:5173"
        )
        return (
            f"{base}/manager/practice?practice_added=1",
            f"{base}/manager/practice",
        )
    # Default (live extension): unchanged.
    return (
        "https://dealersorbit.com/?practice_added=true",
        "https://dealersorbit.com/#pricing",
    )


# Registered BEFORE /checkout/{plan} so the static "practice" path wins over the
# param route (otherwise "practice" would be rejected as an invalid plan).
@router.post("/checkout/practice")
async def create_practice_checkout(
    current_user: Annotated[User, Depends(get_current_user)],
    session: AsyncSession = Depends(get_session),
    payload: Optional[PracticeCheckoutBody] = None,
):
    """
    Start a Checkout session for the Practice add-on ($199/mo). Option A: a SEPARATE
    subscription on the manager's existing Stripe customer. Manager + active
    Dealership plan only. The add-on carries metadata.kind='practice_addon' so the
    webhook routes it to the add-on handler and NEVER touches any user's plan fields.

    Optional body {"return_to":"dashboard"} returns to the manager dashboard after
    checkout; omitted → the original website return URLs (the live extension sends no
    body, so its behavior is unchanged).
    """
    # Auth guards FIRST — a non-manager (or a manager without an active Dealership
    # plan) always gets 403, even before the price is configured.
    if current_user.role != "manager" or not current_user.dealership_id:
        raise HTTPException(status_code=403, detail={"code": "PRACTICE_REQUIRES_DEALERSHIP"})

    ent = await resolve_entitlement(current_user, session)
    if not (ent["status"] == "active" and ent["plan"] == "dealership"):
        raise HTTPException(status_code=403, detail={"code": "PRACTICE_REQUIRES_DEALERSHIP"})

    if not settings.stripe_price_practice:
        # Optional config: if the live price isn't set yet, don't 500 — 503 so prod
        # can boot before the Stripe product exists.
        raise HTTPException(status_code=503, detail="Practice add-on is not available yet.")

    if not current_user.stripe_customer_id:
        customer = stripe.Customer.create(
            email=current_user.email,
            name=current_user.full_name,
            metadata={"user_id": current_user.id, "dealership": current_user.dealership_name},
        )
        current_user.stripe_customer_id = customer.id
        session.add(current_user)
        await session.commit()
        customer_id = customer.id
    else:
        customer_id = current_user.stripe_customer_id

    addon_meta = {
        "kind": "practice_addon",
        "dealership_id": str(current_user.dealership_id),
        "manager_user_id": str(current_user.id),
    }
    success_url, cancel_url = _practice_checkout_urls(payload.return_to if payload else None)
    checkout = stripe.checkout.Session.create(
        customer=customer_id,
        payment_method_types=["card"],
        line_items=[{"price": settings.stripe_price_practice, "quantity": 1}],
        mode="subscription",
        subscription_data={"metadata": addon_meta},
        success_url=success_url,
        cancel_url=cancel_url,
        metadata=addon_meta,
    )
    return {"url": checkout.url, "checkout_url": checkout.url, "session_id": checkout.id}


# ── Create checkout session ───────────────────────────────────
@router.post("/checkout/{plan}")
async def create_checkout_session(
    plan: str,
    current_user: Annotated[User, Depends(get_current_user)],
    session: AsyncSession = Depends(get_session),
):
    """
    Creates a Stripe Checkout session for the given plan.
    Frontend redirects user to the returned url to complete payment.
    """
    if plan not in PRICE_MAP:
        raise HTTPException(status_code=400, detail=f"Invalid plan: {plan}. Choose pro, elite, or dealership.")

    # Create or retrieve Stripe customer. Persist a newly-created customer id
    # immediately so an abandoned checkout doesn't spawn duplicate customers
    # on the next attempt.
    if not current_user.stripe_customer_id:
        customer = stripe.Customer.create(
            email=current_user.email,
            name=current_user.full_name,
            metadata={"user_id": current_user.id, "dealership": current_user.dealership_name},
        )
        customer_id = customer.id
        current_user.stripe_customer_id = customer_id
        session.add(current_user)
        await session.commit()
    else:
        customer_id = current_user.stripe_customer_id

    checkout = stripe.checkout.Session.create(
        customer=customer_id,
        payment_method_types=["card"],
        line_items=[{
            "price": PRICE_MAP[plan],
            "quantity": 1,
        }],
        mode="subscription",
        subscription_data={
            # No Stripe trial — users already got the 7-day / 5-video free trial
            # before subscribing, so charge immediately on checkout.
            "metadata": {"user_id": str(current_user.id), "plan": plan},
        },
        success_url="https://dealersorbit.com/?upgraded=true",
        cancel_url="https://dealersorbit.com/#pricing",
        metadata={"user_id": str(current_user.id), "plan": plan},
    )

    # `url` is the key the extension reads; keep checkout_url/session_id for back-compat.
    return {"url": checkout.url, "plan": plan, "checkout_url": checkout.url, "session_id": checkout.id}


# ── Customer portal ───────────────────────────────────────────
@router.post("/portal")
async def customer_portal(
    current_user: Annotated[User, Depends(get_current_user)],
):
    """
    Opens Stripe's customer portal so users can manage/cancel their subscription.
    """
    if not current_user.stripe_customer_id:
        raise HTTPException(status_code=400, detail="No billing account found.")

    session = stripe.billing_portal.Session.create(
        customer=current_user.stripe_customer_id,
        return_url="https://dealersorbit.com",
    )
    return {"url": session.url, "portal_url": session.url}


# ── Webhook ───────────────────────────────────────────────────
@router.post("/webhook")
async def stripe_webhook(
    request: Request,
    stripe_signature: Annotated[Optional[str], Header(alias="stripe-signature")] = None,
    session: AsyncSession = Depends(get_session),
):
    """
    Stripe sends events here when subscriptions change.
    We update the user's subscription_status accordingly.
    """
    payload = await request.body()

    try:
        stripe.Webhook.construct_event(
            payload, stripe_signature, settings.stripe_webhook_secret
        )
    except stripe.error.SignatureVerificationError:
        raise HTTPException(status_code=400, detail="Invalid webhook signature.")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid webhook payload.")

    # Signature verified above. Parse the same raw bytes as plain JSON so handlers
    # get regular dicts — the StripeObject returned by construct_event doesn't
    # support .get() in stripe v15 (it routes through __getattr__ and raises
    # AttributeError, which was 500ing every customer.subscription.updated event).
    event = json.loads(payload)
    event_type = event.get("type")
    obj = event.get("data", {}).get("object", {})

    # ── Handle events ─────────────────────────────────────────
    # Practice add-on (step 4) events are routed to add-on handlers that touch ONLY
    # the dealership's add-on fields — never a user's subscription_status/purchased_plan.
    if event_type == "checkout.session.completed":
        if (obj.get("metadata") or {}).get("kind") == "practice_addon":
            await _handle_practice_addon_checkout(obj, session)
        else:
            await _handle_checkout_complete(obj, session)

    elif event_type == "customer.subscription.updated":
        if not await _try_handle_addon_subscription(obj, session, event_type):
            await _handle_subscription_updated(obj, session)

    elif event_type in ("customer.subscription.deleted", "customer.subscription.paused"):
        if not await _try_handle_addon_subscription(obj, session, event_type):
            await _handle_subscription_cancelled(obj, session)

    elif event_type == "invoice.payment_failed":
        await _handle_payment_failed(obj, session)

    return {"status": "ok"}


# ── Practice add-on webhook handlers (step 4) ─────────────────
async def _handle_practice_addon_checkout(session_obj: dict, db):
    """A practice-addon Checkout completed → activate the add-on on the dealership.
    NEVER touches any user row (so the dealership-salesperson decouple can't fire)."""
    meta = session_obj.get("metadata") or {}
    dealership_id = meta.get("dealership_id")
    subscription_id = session_obj.get("subscription")
    if not dealership_id:
        return
    dealership = await db.get(Dealership, int(dealership_id))
    if not dealership:
        return

    dealership.practice_addon_subscription_id = subscription_id
    dealership.practice_addon_status = "active"
    # Pull the paid-through date from the subscription. A StripeObject isn't a dict —
    # use [] indexing, never .get() (bug #41).
    try:
        sub = stripe.Subscription.retrieve(subscription_id)
        cpe = sub["current_period_end"]
        if cpe:
            dealership.practice_addon_current_period_end = datetime.utcfromtimestamp(cpe)
    except Exception as e:  # noqa: BLE001
        print(f"[billing] practice addon period fetch failed: {e}")

    db.add(dealership)
    await db.commit()


async def _try_handle_addon_subscription(subscription: dict, db, event_type: str) -> bool:
    """
    If this subscription is a dealership's Practice add-on, update the dealership's
    add-on fields and return True so the caller SKIPS the user-plan handlers.
    Returns False if it's an ordinary plan subscription (caller handles it normally).

    `subscription` here is already a plain dict (json.loads of the raw webhook body).
    """
    sub_id = subscription.get("id")
    meta = subscription.get("metadata") or {}

    dealership = None
    if sub_id:
        dealership = (await db.exec(
            select(Dealership).where(Dealership.practice_addon_subscription_id == sub_id)
        )).first()
    # Fallback for the first event (before the checkout handler stored the id).
    if dealership is None and meta.get("kind") == "practice_addon" and meta.get("dealership_id"):
        dealership = await db.get(Dealership, int(meta["dealership_id"]))

    if dealership is None:
        return False

    dealership.practice_addon_subscription_id = sub_id
    cpe = subscription.get("current_period_end")
    if cpe:
        dealership.practice_addon_current_period_end = datetime.utcfromtimestamp(cpe)

    if event_type in ("customer.subscription.deleted", "customer.subscription.paused"):
        dealership.practice_addon_status = "cancelled"
    elif subscription.get("cancel_at_period_end"):
        # Cancel scheduled — access stays until current_period_end; still "active" now.
        dealership.practice_addon_status = "active"
    else:
        status = subscription.get("status")
        dealership.practice_addon_status = "active" if status in ("active", "trialing") else status

    db.add(dealership)
    await db.commit()
    return True


# ── Webhook helpers ───────────────────────────────────────────
async def _handle_checkout_complete(session_obj: dict, db):
    user_id = int(session_obj["metadata"]["user_id"])
    plan = session_obj["metadata"]["plan"]
    customer_id = session_obj["customer"]
    subscription_id = session_obj["subscription"]

    result = await db.exec(select(User).where(User.id == user_id))
    user = result.first()
    if not user:
        return

    user.stripe_customer_id = customer_id
    user.stripe_subscription_id = subscription_id
    user.subscription_status = "active"  # charged immediately, no Stripe trial
    user.purchased_plan = plan  # pro | elite | dealership

    # If a DEALERSHIP SALESPERSON just bought their OWN plan, split them out into
    # an independent account: keep the dealership's config assigned to them (as
    # their own domain — they may still work there / can request a new one), and
    # drop the dealership link so they leave the manager's roster and are no longer
    # overridden by the dealership-config precedence guardrail. (Managers buying the
    # dealership plan are role='manager' → left untouched.)
    if user.role == "salesperson" and user.dealership_id:
        from app.models.dealership import Dealership
        from app.models.dealer_platform import DealerPlatform
        from app.models.dealer_platform_domain import DealerPlatformDomain
        dealership = await db.get(Dealership, user.dealership_id)
        config_domain = None
        if dealership and dealership.platform_id:
            config_domain = (await db.exec(
                select(DealerPlatformDomain.domain).where(
                    DealerPlatformDomain.platform_id == dealership.platform_id
                )
            )).first()
            if not config_domain:
                platform = await db.get(DealerPlatform, dealership.platform_id)
                if platform and platform.source_url:
                    config_domain = (platform.source_url.replace("https://", "")
                                     .replace("http://", "").replace("www.", "")
                                     .split("/")[0].strip().lower()) or None
        if config_domain:
            user.dealership_url = config_domain   # keep the dealership's config as their own
        user.role = "independent"
        user.dealership_id = None

    db.add(user)
    await db.commit()


async def _handle_subscription_updated(subscription: dict, db):
    customer_id = subscription["customer"]
    status = subscription["status"]  # active | past_due | canceled | trialing

    result = await db.exec(select(User).where(User.stripe_customer_id == customer_id))
    user = result.first()
    if not user:
        return

    # User cancelled but chose "cancel at period end" — they keep access until
    # the period actually ends (customer.subscription.deleted fires then). Do NOT
    # revoke access now; Stripe still reports status "active" during this window.
    if subscription.get("cancel_at_period_end"):
        user.subscription_status = "active"
    else:
        user.subscription_status = "active" if status in ("active", "trialing") else status

    # Keep purchased_plan in sync with the subscription's current price. This is
    # what catches Customer Portal plan switches (upgrade/downgrade), which fire
    # customer.subscription.updated rather than checkout.session.completed.
    plan = _plan_from_subscription(subscription)
    if plan:
        user.purchased_plan = plan

    db.add(user)
    await db.commit()


async def _handle_subscription_cancelled(subscription: dict, db):
    customer_id = subscription["customer"]

    result = await db.exec(select(User).where(User.stripe_customer_id == customer_id))
    user = result.first()
    if not user:
        return

    user.subscription_status = "cancelled"
    db.add(user)
    await db.commit()


async def _handle_payment_failed(invoice: dict, db):
    customer_id = invoice["customer"]

    result = await db.exec(select(User).where(User.stripe_customer_id == customer_id))
    user = result.first()
    if not user:
        return

    user.subscription_status = "past_due"
    db.add(user)
    await db.commit()


# ── Contact Sales ─────────────────────────────────────────────
class ContactSalesRequest(BaseModel):
    name: str
    email: str
    phone: Optional[str] = None
    dealership_name: Optional[str] = None
    message: Optional[str] = None


@router.post("/contact-sales")
@limiter.limit("5/minute")
async def contact_sales(request: Request, payload: ContactSalesRequest):
    """Website 'Contact Sales' form — emails the sales team via Resend."""
    try:
        import resend
        resend.api_key = settings.resend_api_key

        resend.Emails.send({
            'from':    'DealersOrbit <notifications@mail.dealersorbit.com>',
            'to':      ['mail@dealersorbit.com'],
            'subject': f'📞 Contact Sales — {payload.dealership_name or payload.name}',
            'html':    f'''
                <h2>New Contact Sales Request</h2>
                <p><strong>Name:</strong> {payload.name}</p>
                <p><strong>Email:</strong> {payload.email}</p>
                <p><strong>Phone:</strong> {payload.phone or 'Not provided'}</p>
                <p><strong>Dealership:</strong> {payload.dealership_name or 'Not provided'}</p>
                <p><strong>Message:</strong> {payload.message or 'None'}</p>
            ''',
        })
        return {'success': True}
    except Exception as e:
        print(f'Contact sales email failed: {e}')
        raise HTTPException(status_code=500, detail='Failed to send message. Please try again.')
