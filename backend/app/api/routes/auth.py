import asyncio
import secrets
import uuid
from datetime import datetime, timezone, timedelta
from typing import Annotated, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import RedirectResponse
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession as SQLModelAsyncSession

from app.core.database import get_session
from app.core.config import get_settings
from app.core.rate_limit import limiter
from app.core.security import (
    create_access_token,
    get_current_user,
    hash_password,
    verify_password,
)
from app.models.user import User, UserCreate, UserRead, UserUpdate
from app.models.partial_lead import PartialLead
from app.services.config_access import _bare_domain, get_config_access
from app.services.s3 import upload_bytes, create_presigned_download_url, key_exists
from app.services.email import send_verification_email, send_welcome_email
from app.services.refresh_token import (
    issue_refresh_token,
    revoke_all_for_user,
    revoke_refresh_token,
    rotate_refresh_token,
)

router = APIRouter(prefix="/auth", tags=["auth"])

# Spanish voices not in users' ElevenLabs library by default.
# Preview clips are generated once via TTS and cached in S3.
_SPANISH_VOICE_IDS = {
    'zDMHo7CPscBTgfDtPOWl', 'G4IAP30yc6c1gK0csDfu',
    'k8cFOyAg7B9qwBlDDNTC', '9F4C8ztpNUmXkdDDbz3J',
    '8mBRP99B2Ng2QwsJMFQl', '22VndfJPBU7AZORAZZTT',
    'iqH5zmD4xxyGBHUsZ4Gt',
}
_PREVIEW_TEXT = '¡Hola! Estoy aquí para ayudarte a encontrar tu próximo vehículo.'
_voice_preview_cache: dict[str, str] = {}  # voice_id → presigned S3 URL


# ── Register ──────────────────────────────────────────────────
@router.post("/register", status_code=status.HTTP_201_CREATED)
@limiter.limit("5/minute")
async def register(
    request: Request,
    payload: UserCreate,
    session: SQLModelAsyncSession = Depends(get_session),
):
    if not payload.terms_agreed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You must agree to the Terms of Service to create an account.",
        )

    result = await session.exec(select(User).where(User.email == payload.email))
    if result.first():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )

    # Normalize dealership_url — strip protocol and trailing slash, store bare domain/path
    dealership_url = None
    if payload.dealership_url:
        dealership_url = (
            payload.dealership_url
            .strip()
            .rstrip('/')
            .replace('https://', '')
            .replace('http://', '')
            .replace('www.', '')
        )

    first_name = payload.first_name.strip()
    last_name = payload.last_name.strip()
    full_name = f'{first_name} {last_name}'.strip()

    signup_plan = payload.signup_plan if payload.signup_plan in ('individual', 'dealership') else 'individual'

    # Dealership-plan signups become managers (they'll own a Dealership + team
    # in later parts); everyone else is a salesperson. Only the dealership path
    # changes here — the individual path keeps the prior default.
    role = "manager" if signup_plan == "dealership" else "salesperson"

    token = str(uuid.uuid4())
    user = User(
        email=payload.email.lower().strip(),
        first_name=first_name,
        last_name=last_name,
        full_name=full_name,
        dealership_name=payload.dealership_name or '',
        hashed_password=hash_password(payload.password),
        phone_number=payload.phone_number or None,
        role=role,
        subscription_status="trial",
        signup_plan=signup_plan,
        trial_ends_at=datetime.utcnow() + timedelta(days=7),
        is_verified=False,
        verification_token=token,
        elevenlabs_voice_id="Gubgw9l4dtIoQA9YZHgx",  # Brian — default voice
        elevenlabs_voice_id_es="zDMHo7CPscBTgfDtPOWl",  # Claus — default Spanish voice
        dealership_url=dealership_url,
        terms_agreed_at=datetime.utcnow(),
    )

    session.add(user)
    await session.commit()
    await session.refresh(user)

    send_verification_email(to=user.email, full_name=user.full_name, token=token)

    # Notify sales team of dealership-plan trial signups so they can reach out
    if signup_plan == 'dealership':
        try:
            import resend
            settings = get_settings()
            resend.api_key = settings.resend_api_key

            resend.Emails.send({
                'from':    'DealersOrbit <notifications@mail.dealersorbit.com>',
                'to':      ['mail@dealersorbit.com'],
                'subject': f'🏢 New Dealership Signup — {user.dealership_name or user.email}',
                'html':    f'''
                    <h2>New Dealership Plan Trial Signup</h2>
                    <p><strong>Name:</strong> {user.full_name}</p>
                    <p><strong>Email:</strong> {user.email}</p>
                    <p><strong>Phone:</strong> {user.phone_number or 'Not provided'}</p>
                    <p><strong>Dealership:</strong> {user.dealership_name or 'Not provided'}</p>
                    <p><strong>Dealership URL:</strong> {user.dealership_url or 'Not provided'}</p>
                    <p>They're on a 7-day trial (5 videos) with full Elite features.</p>
                    <p><strong>Action:</strong> Reach out to discuss multi-rooftop / team setup.</p>
                ''',
            })
        except Exception as e:
            print(f'Failed to send dealership signup notification: {e}')

    # Admin notification for every new signup
    try:
        import resend
        settings = get_settings()
        resend.api_key = settings.resend_api_key

        resend.Emails.send({
            'from':    'DealersOrbit <notifications@mail.dealersorbit.com>',
            'to':      ['mail@dealersorbit.com'],
            'subject': f'✅ New Signup — {user.first_name} {user.last_name}',
            'html':    f'''
                <h2>New User Registered</h2>
                <p><strong>Name:</strong> {user.first_name} {user.last_name}</p>
                <p><strong>Email:</strong> {user.email}</p>
                <p><strong>Phone:</strong> {user.phone_number or 'Not provided'}</p>
                <p><strong>Dealership:</strong> {user.dealership_name or 'Not provided'}</p>
                <p><strong>Signup plan:</strong> {user.signup_plan}</p>
            ''',
        })
    except Exception as e:
        print(f'Failed to send new-signup admin notification: {e}')

    return {"message": "Account created! Please check your email to verify your account."}


# ── Verify email ───────────────────────────────────────────────
@router.get("/verify")
async def verify_email(
    token: Annotated[str, Query()],
    session: Annotated[SQLModelAsyncSession, Depends(get_session)],
):
    result = await session.exec(
        select(User).where(User.verification_token == token)
    )
    user = result.first()

    if not user:
        return RedirectResponse("https://dealersorbit.com/verified?status=invalid")

    user.is_verified = True
    user.verification_token = None
    user.updated_at = datetime.utcnow()
    session.add(user)
    await session.commit()

    send_welcome_email(to=user.email, full_name=user.full_name)

    return RedirectResponse("https://dealersorbit.com/verified")


# ── Login ─────────────────────────────────────────────────────
@router.post("/login")
@limiter.limit("10/minute")
async def login(
    request: Request,
    form: OAuth2PasswordRequestForm = Depends(),
    # Mobile app opt-in. When `client == "app"`, the response ADDS a refresh token;
    # without it the response is byte-for-byte what the extension/website already get
    # (API-versioning rule). `device_label` is an optional human label ("iPhone").
    client: Optional[str] = Form(default=None),
    device_label: Optional[str] = Form(default=None),
    session: SQLModelAsyncSession = Depends(get_session),
):
    result = await session.exec(select(User).where(User.email == form.username))
    user = result.first()

    if not user or not verify_password(form.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is disabled.",
        )

    settings = get_settings()
    if not user.is_verified and not settings.skip_email_verification:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Please verify your email before signing in. Check your inbox for the verification link.",
        )

    token = create_access_token(user_id=user.id)
    response = {"access_token": token, "token_type": "bearer"}

    # App clients get a long-lived, rotating refresh token in addition to the normal
    # 24h access token. The access token's lifetime is unchanged for every client.
    if client == "app":
        raw_refresh, row = await issue_refresh_token(session, user.id, device_label)
        response["refresh_token"] = raw_refresh
        response["refresh_token_expires_at"] = row.expires_at.isoformat()

    return response


# ── Refresh / logout (mobile app) ─────────────────────────────
class RefreshRequest(BaseModel):
    refresh_token: str


class LogoutRequest(BaseModel):
    refresh_token: str
    push_token: Optional[str] = None


@router.post("/refresh")
@limiter.limit("30/minute")
async def refresh_token(
    request: Request,
    payload: RefreshRequest,
    session: SQLModelAsyncSession = Depends(get_session),
):
    """
    Exchange a valid refresh token for a new access token AND a new refresh token
    (rotation). A reused (already-rotated) or revoked token revokes the whole chain
    and 401s — the app then sends the rep back to Login.
    """
    result, reason = await rotate_refresh_token(session, payload.refresh_token)
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token. Please log in again.",
        )
    user_id, new_raw, new_row = result
    access = create_access_token(user_id=user_id)
    return {
        "access_token": access,
        "token_type": "bearer",
        "refresh_token": new_raw,
        "refresh_token_expires_at": new_row.expires_at.isoformat(),
    }


@router.post("/logout")
@limiter.limit("30/minute")
async def logout(
    request: Request,
    payload: LogoutRequest,
    session: SQLModelAsyncSession = Depends(get_session),
):
    """
    Revoke a refresh token (sign-out). No auth header required — the refresh token
    itself is the credential, so this works even after the access token has expired.
    If a push token is passed, deregister (disable) it too. Always returns success
    (idempotent; never leaks whether the token existed).
    """
    await revoke_refresh_token(session, payload.refresh_token)
    if payload.push_token:
        from app.services.push import disable_push_token
        await disable_push_token(session, payload.push_token.strip())
    return {"message": "Logged out."}


# ── Password reset ────────────────────────────────────────────
class ForgotPasswordRequest(BaseModel):
    email: str


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str


@router.post("/forgot-password")
@limiter.limit("5/minute")
async def forgot_password(
    request: Request,
    payload: ForgotPasswordRequest,
    session: SQLModelAsyncSession = Depends(get_session),
):
    result = await session.exec(
        select(User).where(User.email == payload.email.lower().strip())
    )
    user = result.first()

    # Always return generic success — never reveal whether an email exists.
    generic_response = {
        "message": "If an account exists with that email, a reset link has been sent."
    }

    if not user:
        return generic_response

    # Naive UTC datetimes throughout — PostgreSQL TIMESTAMP WITHOUT TIME ZONE
    # rejects timezone-aware datetimes (see CLAUDE.md bug #24).
    token = secrets.token_urlsafe(32)
    user.password_reset_token = token
    user.password_reset_expires_at = datetime.utcnow() + timedelta(hours=1)
    session.add(user)
    await session.commit()

    try:
        import resend
        settings = get_settings()
        resend.api_key = settings.resend_api_key

        reset_url = f"https://dealersorbit.com/reset-password?token={token}"

        resend.Emails.send({
            "from": "DealersOrbit <notifications@mail.dealersorbit.com>",
            "to": [user.email],
            "subject": "Reset your DealersOrbit password",
            "html": f"""
                <div style="font-family:-apple-system,sans-serif;max-width:480px;margin:0 auto;padding:20px">
                  <h2>Reset your password</h2>
                  <p>Hi {user.first_name or user.full_name},</p>
                  <p>Click the button below to reset your DealersOrbit password. This link expires in 1 hour.</p>
                  <a href="{reset_url}" style="display:inline-block;background:#1a56db;color:white;
                     padding:12px 24px;border-radius:8px;text-decoration:none;font-weight:700;margin:16px 0">
                    Reset Password
                  </a>
                  <p style="font-size:12px;color:#9ca3af">
                    If you didn't request this, you can safely ignore this email.
                  </p>
                </div>
            """,
        })
    except Exception as e:  # noqa: BLE001
        print(f"Failed to send reset email: {e}")

    return generic_response


@router.post("/reset-password")
async def reset_password(
    payload: ResetPasswordRequest,
    session: Annotated[SQLModelAsyncSession, Depends(get_session)],
):
    result = await session.exec(
        select(User).where(User.password_reset_token == payload.token)
    )
    user = result.first()

    if not user:
        raise HTTPException(status_code=400, detail="Invalid or expired reset link.")

    if (
        not user.password_reset_expires_at
        or user.password_reset_expires_at < datetime.utcnow()
    ):
        raise HTTPException(
            status_code=400,
            detail="This reset link has expired. Please request a new one.",
        )

    if len(payload.new_password) < 8:
        raise HTTPException(
            status_code=400, detail="Password must be at least 8 characters."
        )

    user.hashed_password = hash_password(payload.new_password)
    user.password_reset_token = None
    user.password_reset_expires_at = None
    session.add(user)
    await session.commit()

    # A password reset invalidates every app session: revoke all of the user's
    # refresh tokens so a lost/stolen phone's long-lived session dies here. The
    # extension is unaffected (it holds no refresh token; its 24h JWT still works
    # until it expires — unchanged prior behavior).
    await revoke_all_for_user(session, user.id)

    return {"message": "Password reset successfully. You can now log in."}


# ── Support contact ───────────────────────────────────────────
class SupportRequest(BaseModel):
    subject: str
    message: str


@router.post("/support/contact")
@limiter.limit("5/minute")
async def contact_support(
    request: Request,
    payload: SupportRequest,
    current_user: User = Depends(get_current_user),
):
    """
    In-extension "Contact Support" form. Emails mail@dealersorbit.com with the
    user's context (plan, dealership, extension version) auto-attached so
    support has what it needs without a back-and-forth.
    """
    try:
        import resend
        settings = get_settings()
        resend.api_key = settings.resend_api_key

        resend.Emails.send({
            "from": "DealersOrbit <notifications@mail.dealersorbit.com>",
            "to": ["mail@dealersorbit.com"],
            "reply_to": current_user.email,
            "subject": f"🆘 Support Request — {payload.subject}",
            "html": f"""
                <h2>Support Request</h2>
                <p><strong>From:</strong> {current_user.full_name} ({current_user.email})</p>
                <p><strong>Dealership:</strong> {current_user.dealership_name or 'N/A'}</p>
                <p><strong>Plan:</strong> {current_user.purchased_plan or current_user.subscription_status}</p>
                <p><strong>Extension version:</strong> {current_user.last_extension_version or 'Unknown'}</p>
                <p><strong>App version:</strong> {(current_user.last_app_version + ' (' + current_user.last_app_platform + ')') if current_user.last_app_version else 'None'}</p>
                <hr>
                <p><strong>Subject:</strong> {payload.subject}</p>
                <p><strong>Message:</strong></p>
                <p>{payload.message}</p>
            """,
        })
        return {"success": True}
    except Exception as e:  # noqa: BLE001
        print(f"Support email failed: {e}")
        raise HTTPException(
            status_code=500,
            detail="Failed to send. Please email mail@dealersorbit.com directly.",
        )


# ── Me ────────────────────────────────────────────────────────

async def _build_me_response(
    user: User,
    session: SQLModelAsyncSession,
) -> dict:
    """
    Build the full /auth/me response for the given user.
    Shared by GET and PATCH so both return the same shape with effective
    entitlement overlay applied — fixes bug #82 root cause.
    """
    # Domains + required taglines. DEALER TAKES PRECEDENCE: if the user is in a
    # dealership with an active config, they inherit that config's domain(s) only.
    # Logic lives in config_access so the inventory-sync domain check reuses it.
    _ca = await get_config_access(user, session)
    allowed_config_domains = _ca["allowed_config_domains"]
    dealership_required_tagline = _ca["required_tagline"]
    dealership_required_tagline_es = _ca["required_tagline_es"]

    settings = get_settings()
    now = datetime.now(timezone.utc)
    subscription_message = None
    is_blocked = False

    # Effective entitlement (dealership inheritance). eff_status/eff_plan are what
    # the extension shows + gates on — a dealership salesperson reads 'active' /
    # 'dealership' even though their own row is trial/none.
    from app.services.entitlement import resolve_entitlement
    ent = await resolve_entitlement(user, session)
    eff_status, eff_plan, ent_source = ent["status"], ent["plan"], ent["source"]

    # Practice add-on access (step 4) — additive object; everything else is byte-
    # identical. Shared by GET + PATCH via this builder (housekeeping rule).
    from app.services.practice_access import resolve_practice_access
    practice = await resolve_practice_access(user, session)

    # Effective app video theme (app phase 3) — the app's main send path uses this so
    # it never guesses: user.default_video_theme if set, else the rep's most-used
    # theme from ad_events, else 'family'. Additive; other clients ignore it.
    from app.services.video_theme import resolve_effective_theme
    effective_video_theme = await resolve_effective_theme(session, user)

    if ent_source == "dealership":
        pass  # inherited active — not blocked
    elif ent_source == "dealership_inactive":
        subscription_message = "dealership_inactive"
        is_blocked = True
    elif eff_status == "trial":
        if user.trial_ends_at is not None:
            trial_end = user.trial_ends_at
            if trial_end.tzinfo is None:
                trial_end = trial_end.replace(tzinfo=timezone.utc)
            # Dev bypass: never block the test account
            is_dev = bool(settings.dev_test_email and user.email == settings.dev_test_email)
            if not is_dev and now > trial_end:
                subscription_message = "trial_expired"
                is_blocked = True
    elif eff_status == "past_due":
        updated = user.updated_at
        if updated is not None:
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            grace_end = updated + timedelta(days=3)
        else:
            grace_end = now
        if now > grace_end:
            subscription_message = "past_due"
            is_blocked = True
    elif eff_status in ("cancelled", "inactive"):
        subscription_message = "cancelled"
        is_blocked = True

    return {
        **UserRead.model_validate(user).model_dump(),
        # Override with EFFECTIVE plan/status so the extension shows "Dealership"
        # and gates correctly for inherited team members (bug #82 root cause fix).
        "subscription_status": eff_status,
        "purchased_plan": eff_plan,
        "plan_source": ent_source,  # 'own' | 'dealership' | 'dealership_inactive'
        "dealership_required_tagline": dealership_required_tagline,
        "dealership_required_tagline_es": dealership_required_tagline_es,
        "subscription_message": subscription_message,
        "is_blocked": is_blocked,
        "allowed_config_domains": allowed_config_domains,
        "practice": practice,
        "effective_video_theme": effective_video_theme,
    }


@router.get("/me")
async def me(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[SQLModelAsyncSession, Depends(get_session)],
):
    return await _build_me_response(current_user, session)


@router.get("/voices/preloaded")
async def get_preloaded_voices(
    current_user: Annotated[User, Depends(get_current_user)],
):
    """Return preloaded voices with ElevenLabs preview URLs"""
    import httpx

    PRELOADED_VOICE_IDS = {
        # English
        'Gubgw9l4dtIoQA9YZHgx',  # Brian
        'onwK4e9ZLuTAKqWW03F9',  # Daniel
        'FGY2WhTYpPnrIDTdsKH5',  # Laura
        'OYTbf65OHHFELVut7v2H',  # Hope
        'pNInz6obpgDQGcFmaJgB',  # Adam
        'cjVigY5qzO86Huf0OWal',  # Eric
        'TX3LPaxmHKxFdv7VOQHJ',  # Liam
        'JBFqnCBsd6RMkjVDRZzb',  # George
        'IKne3meq5aSn9XLyUdCD',  # Charlie
        'bIHbv24MWmeRgasZH58o',  # Will
        'pqHfZKP75CvOlQylNhV4',  # Bill
        'iP95p4xoKVk53GoZ742B',  # Chris
        # Spanish
        'zDMHo7CPscBTgfDtPOWl',  # Claus
        'G4IAP30yc6c1gK0csDfu',  # Juan
        'k8cFOyAg7B9qwBlDDNTC',  # Miguel
        '9F4C8ztpNUmXkdDDbz3J',  # Dan
        '8mBRP99B2Ng2QwsJMFQl',  # El Faraon
        '22VndfJPBU7AZORAZZTT',  # Valeria
        'iqH5zmD4xxyGBHUsZ4Gt',  # Lis
    }

    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                'https://api.elevenlabs.io/v1/voices',
                headers={'xi-api-key': settings.elevenlabs_api_key},
            )
            if not resp.is_success:
                raise Exception(f'ElevenLabs API error: {resp.status_code}')

            all_voices = resp.json().get('voices', [])
            preview_map = {
                v['voice_id']: v.get('preview_url')
                for v in all_voices
                if v['voice_id'] in PRELOADED_VOICE_IDS and v.get('preview_url')
            }

            # For Spanish voices not in the user's library, generate a TTS preview
            # clip once and cache it in S3 so every user gets previews on first load.
            missing_spanish = _SPANISH_VOICE_IDS - set(preview_map.keys())
            for voice_id in missing_spanish:
                # 1. In-memory cache (avoids presigned URL regeneration each request)
                if voice_id in _voice_preview_cache:
                    preview_map[voice_id] = _voice_preview_cache[voice_id]
                    continue

                s3_key = f'voice_previews/{voice_id}.mp3'

                # 2. Already generated and in S3
                if key_exists(s3_key):
                    url = create_presigned_download_url(s3_key, expires_in=604800)
                    _voice_preview_cache[voice_id] = url
                    preview_map[voice_id] = url
                    continue

                # 3. Generate TTS preview and upload to S3 (runs once per voice ever)
                try:
                    tts = await client.post(
                        f'https://api.elevenlabs.io/v1/text-to-speech/{voice_id}',
                        headers={
                            'xi-api-key':   settings.elevenlabs_api_key,
                            'Content-Type': 'application/json',
                        },
                        json={
                            'text':           _PREVIEW_TEXT,
                            'model_id':       'eleven_turbo_v2',
                            'voice_settings': {'stability': 0.5, 'similarity_boost': 0.75},
                        },
                        timeout=30.0,
                    )
                    if tts.is_success:
                        upload_bytes(tts.content, s3_key, 'audio/mpeg')
                        url = create_presigned_download_url(s3_key, expires_in=604800)
                        _voice_preview_cache[voice_id] = url
                        preview_map[voice_id] = url
                        print(f'Generated voice preview for {voice_id}')
                except Exception as e:
                    print(f'Voice preview generation failed for {voice_id}: {e}')

            return {'preview_urls': preview_map}
    except Exception as e:
        print(f'Could not fetch ElevenLabs preview URLs: {e}')
        return {'preview_urls': {}}


@router.patch("/me")
async def update_me(
    payload: UserUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[SQLModelAsyncSession, Depends(get_session)],
):
    updates = payload.model_dump(exclude_unset=True)
    for key, value in updates.items():
        setattr(current_user, key, value)
    # Normalize empty string → None for optional text fields
    if updates.get("custom_tagline") == "":
        current_user.custom_tagline = None
    if updates.get("custom_tagline_es") == "":
        current_user.custom_tagline_es = None
    # Quick launch URLs — strip whitespace, empty → None
    if payload.cars_com_url is not None:
        current_user.cars_com_url = payload.cars_com_url.strip() or None
    if payload.cargurus_url is not None:
        current_user.cargurus_url = payload.cargurus_url.strip() or None
    if payload.dealer_inventory_url is not None:
        # Strip campaign query params / fragments (utm_*, gclid, gbraid, etc.) —
        # a pasted landing/ppc link like ".../?utm_source=google&gclid=..." should
        # be stored as the clean site URL for config generation + domain mapping.
        _inv = payload.dealer_inventory_url.strip().split("#")[0].split("?")[0].strip()
        current_user.dealer_inventory_url = _inv or None
    # Validate preferred_language
    if "preferred_language" in updates:
        if updates["preferred_language"] not in ("en", "es"):
            current_user.preferred_language = "en"
    # Validate highlights_language (Dealership-tab talking points) — invalid → 'en'
    if "highlights_language" in updates:
        if updates["highlights_language"] not in ("en", "es"):
            current_user.highlights_language = "en"
    # ── Video style normalization/validation ──────────────────
    if "video_top_text_mode" in updates:
        if updates["video_top_text_mode"] not in ("hook_then_vehicle", "vehicle_only", "custom"):
            current_user.video_top_text_mode = "hook_then_vehicle"
    if "video_cta_mode" in updates:
        if updates["video_cta_mode"] not in ("phone", "dm", "custom"):
            current_user.video_cta_mode = "phone"
    if updates.get("video_band_color") is not None:
        current_user.video_band_color = (payload.video_band_color or "").strip() or "#0d1f3c"
    if updates.get("video_top_custom_text") == "":
        current_user.video_top_custom_text = None
    if updates.get("video_cta_custom_text") == "":
        current_user.video_cta_custom_text = None
    if "video_orientation" in updates:
        if updates["video_orientation"] not in ("vertical", "horizontal"):
            current_user.video_orientation = "vertical"
    # ── App settings (app phase 3) ─────────────────────────────
    # default_video_theme: must be a standard theme, else clear it (→ app falls back
    # to the server-computed effective_video_theme). Empty string also clears it.
    if "default_video_theme" in updates:
        from app.services.video_theme import STANDARD_THEMES
        val = (updates["default_video_theme"] or "").strip()
        current_user.default_video_theme = val if val in STANDARD_THEMES else None
    if "app_price_display" in updates:
        if updates["app_price_display"] not in ("full", "msrp_only"):
            current_user.app_price_display = "full"
    current_user.updated_at = datetime.utcnow()
    session.add(current_user)
    await session.commit()
    await session.refresh(current_user)

    return await _build_me_response(current_user, session)


# ── Request dealer site configuration ─────────────────────────
@router.post("/request-dealer-config")
async def request_dealer_config(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[SQLModelAsyncSession, Depends(get_session)],
):
    """Paid user requests manual dealer site configuration."""

    # Must be on a paid plan
    if current_user.subscription_status not in ("active",):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Dealer site configuration is available on paid plans.",
        )

    if not current_user.dealer_inventory_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please save your dealer inventory URL first.",
        )

    # Mark as requested
    current_user.dealer_config_requested = True
    current_user.dealer_config_requested_at = datetime.utcnow()
    session.add(current_user)
    await session.commit()
    await session.refresh(current_user)

    # Send email notification via Resend
    try:
        import resend
        settings = get_settings()
        resend.api_key = settings.resend_api_key

        resend.Emails.send({
            'from':    'DealersOrbit <notifications@mail.dealersorbit.com>',
            'to':      ['mail@dealersorbit.com'],
            'subject': f'Dealer Config Request — {current_user.dealership_name or current_user.email}',
            'html':    f'''
                <h2>New Dealer Site Configuration Request</h2>
                <p><strong>User:</strong> {current_user.full_name} ({current_user.email})</p>
                <p><strong>Dealership:</strong> {current_user.dealership_name or "Not set"}</p>
                <p><strong>Inventory URL:</strong> <a href="{current_user.dealer_inventory_url}">{current_user.dealer_inventory_url}</a></p>
                <p><strong>Subscription:</strong> {current_user.subscription_status}</p>
                <p><strong>Requested at:</strong> {current_user.dealer_config_requested_at}</p>
                <hr>
                <p>Log in to approve: <a href="https://api.dealersorbit.com/docs">Admin panel</a></p>
            ''',
        })
    except Exception as e:
        print(f'Failed to send config request email: {e}')

    return {
        'message': 'Configuration request submitted. Your dealer site will be configured within 24 hours.',
        'requested_at': current_user.dealer_config_requested_at,
    }


@router.post("/record-trial-use")
async def record_trial_use(
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[SQLModelAsyncSession, Depends(get_session)],
):
    """
    Increment trial_video_count for photos-only listings.

    Photos-only ads never hit the video pipeline, so the pipeline's own
    increment never fires for them. This endpoint lets the extension record
    a use after a photos-only job completes, keeping the 5-item cap consistent
    across all ad types.

    No-ops silently for non-trial users so the call site doesn't need to branch.
    Returns the new count so the extension can update its local cache.
    """
    if current_user.subscription_status != 'trial':
        return {'trial_video_count': current_user.trial_video_count}

    current_user.trial_video_count = (current_user.trial_video_count or 0) + 1
    session.add(current_user)
    await session.commit()
    await session.refresh(current_user)

    return {'trial_video_count': current_user.trial_video_count}


# ── Step 1 partial-lead capture ───────────────────────────────

async def _check_and_send_lead_email(lead_id: int):
    """
    Runs 60 seconds after Step 1 completion.
    If the user hasn't finished registration (no User row with this email),
    sends an admin notification to mail@dealersorbit.com.
    """
    await asyncio.sleep(60)

    from app.core.database import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        lead = await session.get(PartialLead, lead_id)
        if not lead or lead.lead_email_sent:
            return

        result = await session.exec(select(User).where(User.email == lead.email))
        if result.first():
            return

        try:
            import resend
            settings = get_settings()
            resend.api_key = settings.resend_api_key

            resend.Emails.send({
                'from':    'DealersOrbit <notifications@mail.dealersorbit.com>',
                'to':      ['mail@dealersorbit.com'],
                'subject': f'🔥 New Lead — {lead.first_name} {lead.last_name}',
                'html':    f'''
                    <h2>New Lead (Step 1 completed, registration not finished)</h2>
                    <p><strong>Name:</strong> {lead.first_name} {lead.last_name}</p>
                    <p><strong>Email:</strong> {lead.email}</p>
                    <p><strong>Phone:</strong> {lead.phone_number or 'Not provided'}</p>
                    <p><strong>Captured at:</strong> {lead.created_at}</p>
                ''',
            })
            lead.lead_email_sent = True
            session.add(lead)
            await session.commit()
        except Exception as e:
            print(f'Failed to send lead email: {e}')


class Step1LeadRequest(BaseModel):
    first_name:   str
    last_name:    str
    email:        str
    phone_number: Optional[str] = None


@router.post('/leads/step1-complete')
async def capture_step1_lead(
    payload: Step1LeadRequest,
    background_tasks: BackgroundTasks,
    session: SQLModelAsyncSession = Depends(get_session),
):
    lead = PartialLead(
        first_name=payload.first_name.strip(),
        last_name=payload.last_name.strip(),
        email=payload.email.lower().strip(),
        phone_number=payload.phone_number or None,
    )
    session.add(lead)
    await session.commit()
    await session.refresh(lead)

    background_tasks.add_task(_check_and_send_lead_email, lead.id)

    return {'lead_id': lead.id}
