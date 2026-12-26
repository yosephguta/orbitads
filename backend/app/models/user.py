from __future__ import annotations
from datetime import datetime, timezone, timedelta
from typing import Optional
from sqlmodel import Field, SQLModel


# ── Shared base ───────────────────────────────────────────────
class UserBase(SQLModel):
    email: str = Field(unique=True, index=True, max_length=255)
    full_name: str = Field(max_length=255)
    first_name: Optional[str] = Field(default=None, max_length=100)
    last_name: Optional[str] = Field(default=None, max_length=100)
    dealership_name: str = Field(max_length=255, default="")
    is_active: bool = Field(default=True)
    is_verified: bool = Field(default=False)
    verification_token: Optional[str] = Field(default=None, max_length=255)
    elevenlabs_voice_id: Optional[str] = Field(default=None, max_length=255)
    phone_number: Optional[str] = Field(default=None, max_length=20)
    outro_volume: float = Field(default=2.0)
    custom_tagline: Optional[str] = Field(default=None, max_length=200)
    preferred_language: str = Field(default='en', max_length=10)
    elevenlabs_voice_id_es: Optional[str] = Field(default='zDMHo7CPscBTgfDtPOWl', max_length=100)
    custom_tagline_es: Optional[str] = Field(default=None, max_length=200)
    # Dealership-tab highlights language ('en' | 'es') — chosen in Settings.
    highlights_language: str = Field(
        default='en', max_length=2,
        sa_column_kwargs={'server_default': 'en'},
    )

    # ── Video style (9:16 band/text/CTA customization) ────────
    video_band_color: Optional[str] = Field(default='#0d1f3c', max_length=20)  # top/bottom band bg
    video_top_text_mode: str = Field(default='hook_then_vehicle', max_length=30)  # hook_then_vehicle | vehicle_only | custom
    video_top_custom_text: Optional[str] = Field(default=None, max_length=200)
    video_cta_mode: str = Field(default='phone', max_length=20)  # phone | dm | custom (phone falls back to dm when no phone saved)
    video_cta_custom_text: Optional[str] = Field(default=None, max_length=200)
    # Video orientation — vertical 9:16 (default) | horizontal 16:9. Stamped onto
    # each job at creation (POST /jobs); vertical stays the default.
    video_orientation: str = Field(
        default='vertical', max_length=10,
        sa_column_kwargs={'server_default': 'vertical'},
    )

    # ── Mobile app settings (app phase 3) ─────────────────────
    # Default theme for videos the rep makes IN THE APP. NULL → the app uses the
    # server-computed effective_video_theme (most-used from ad_events, else 'family').
    default_video_theme: Optional[str] = Field(default=None, max_length=50)
    # How prices are shown in the APP only ('full' = with discounts/rebates, i.e. the
    # approved advertised price; 'msrp_only' = MSRP). Does NOT affect videos, the
    # share page, or the text message — those always use the advertised price.
    app_price_display: str = Field(
        default='full', max_length=20,
        sa_column_kwargs={'server_default': 'full'},
    )

    # ── Multi-user / billing fields ───────────────────────────
    dealership_url: Optional[str] = Field(default=None, max_length=500)
    dealership_id: Optional[int] = Field(default=None, foreign_key='dealerships.id')
    role: str = Field(default='independent', max_length=50)  # independent | salesperson | manager | admin
    subscription_status: str = Field(default="trial", max_length=50)  # trial | active | cancelled | past_due
    signup_plan: str = Field(default='individual', max_length=20)  # individual | dealership
    purchased_plan: Optional[str] = Field(default=None, max_length=20)  # pro | elite | dealership | None (trial/unpaid)
    stripe_customer_id: Optional[str] = Field(default=None, max_length=255)
    stripe_subscription_id: Optional[str] = Field(default=None, max_length=255)
    trial_ends_at: Optional[datetime] = Field(default=None)
    terms_agreed_at: Optional[datetime] = Field(default=None)

    # ── Trial usage + quick launch URLs ───────────────────────
    trial_video_count: int = Field(default=0)
    cars_com_url: Optional[str] = Field(default=None, max_length=500)
    cargurus_url: Optional[str] = Field(default=None, max_length=500)
    dealer_inventory_url: Optional[str] = Field(default=None, max_length=500)
    dealer_config_requested: bool = Field(default=False)
    dealer_config_requested_at: Optional[datetime] = Field(default=None)

    # ── Extension version tracking (backward-compat visibility) ───
    last_extension_version: Optional[str] = Field(default=None, max_length=20)

    # ── Mobile app version tracking (mirrors the extension pattern) ───
    # Set from X-App-Version / X-App-Platform headers on each authenticated app
    # request (change-only, best-effort). NULL for extension-only users.
    last_app_version: Optional[str] = Field(default=None, max_length=20)
    last_app_platform: Optional[str] = Field(default=None, max_length=20)  # 'ios' | 'android'

    # ── Password reset ────────────────────────────────────────────
    password_reset_token: Optional[str] = Field(default=None, max_length=100)
    password_reset_expires_at: Optional[datetime] = Field(default=None)


# ── Database table ────────────────────────────────────────────
class User(UserBase, table=True):
    __tablename__ = "users"
    id: Optional[int] = Field(default=None, primary_key=True)
    hashed_password: str
    created_at: datetime = Field(
        default_factory=datetime.utcnow
    )
    updated_at: datetime = Field(
        default_factory=datetime.utcnow
    )


# ── API: Registration input ───────────────────────────────────
class UserCreate(SQLModel):
    first_name: str
    last_name: str
    email: str
    password: str
    phone_number: Optional[str] = None
    dealership_name: Optional[str] = None
    dealership_url: Optional[str] = None
    terms_agreed: bool = False
    signup_plan: str = 'individual'  # individual | dealership


# ── API: Response shape ───────────────────────────────────────
class UserRead(SQLModel):
    id: int
    email: str
    full_name: str
    first_name: Optional[str]
    last_name: Optional[str]
    dealership_name: str
    is_active: bool
    is_verified: bool
    dealership_id: Optional[int]
    role: str
    subscription_status: str
    signup_plan: str
    purchased_plan: Optional[str]
    elevenlabs_voice_id: Optional[str]
    phone_number: Optional[str]
    trial_ends_at: Optional[datetime]
    custom_tagline: Optional[str]
    preferred_language: str
    elevenlabs_voice_id_es: Optional[str]
    custom_tagline_es: Optional[str]
    highlights_language: str
    video_band_color: Optional[str]
    video_top_text_mode: str
    video_top_custom_text: Optional[str]
    video_cta_mode: str
    video_cta_custom_text: Optional[str]
    video_orientation: str
    default_video_theme: Optional[str]
    app_price_display: str
    dealership_url: Optional[str]
    terms_agreed_at: Optional[datetime]
    trial_video_count: int
    cars_com_url: Optional[str]
    cargurus_url: Optional[str]
    dealer_inventory_url: Optional[str]
    dealer_config_requested: bool
    dealer_config_requested_at: Optional[datetime]
    created_at: datetime


# ── API: Update shape ─────────────────────────────────────────
class UserUpdate(SQLModel):
    full_name: Optional[str] = None
    dealership_name: Optional[str] = None
    elevenlabs_voice_id: Optional[str] = None
    phone_number: Optional[str] = None
    custom_tagline: Optional[str] = None
    preferred_language: Optional[str] = None
    elevenlabs_voice_id_es: Optional[str] = None
    custom_tagline_es: Optional[str] = None
    highlights_language: Optional[str] = None
    video_band_color: Optional[str] = None
    video_top_text_mode: Optional[str] = None
    video_top_custom_text: Optional[str] = None
    video_cta_mode: Optional[str] = None
    video_cta_custom_text: Optional[str] = None
    video_orientation: Optional[str] = None
    default_video_theme: Optional[str] = None
    app_price_display: Optional[str] = None
    dealership_url: Optional[str] = None
    cars_com_url: Optional[str] = None
    cargurus_url: Optional[str] = None
    dealer_inventory_url: Optional[str] = None
