from pydantic_settings import BaseSettings, SettingsConfigDict
from functools import lru_cache


class Settings(BaseSettings):
    """
    All app configuration lives here.
    Values are read from the .env file automatically.
    If a value is missing from .env and has no default, the app
    will refuse to start — which is intentional. Better to crash
    early than to run with a missing API key.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",   # tolerate stray/retired env vars (e.g. old stripe_price_starter)
    )

    # ── App ───────────────────────────────────────────────────
    app_name: str = "DealersOrbit"
    app_version: str = "0.1.0"
    environment: str = "development"   # development | production
    debug: bool = False

    # ── Development Only ──────────────────────────────────────
    skip_email_verification: bool = False   # bypass verification in dev
    dev_test_email: str = ""                # email that bypasses trial expiry (dev only)

    # ── Database ──────────────────────────────────────────────
    # Full connection string including username, password, host, db name
    # Format: postgresql+asyncpg://USER:PASSWORD@HOST:PORT/DBNAME
    database_url: str

    # ── Auth / JWT ────────────────────────────────────────────
    # Used to sign and verify login tokens
    # Generate with: openssl rand -hex 32
    secret_key: str
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 60 * 24   # 24 hours

    # ── AWS ───────────────────────────────────────────────────
    aws_access_key_id: str
    aws_secret_access_key: str
    aws_region: str = "us-east-1"
    s3_bucket_name: str

    # ── AI Services ───────────────────────────────────────────
    anthropic_api_key: str
    elevenlabs_api_key: str = ""    # Phase 2 — blank for now
    heygen_api_key: str = ""        # Phase 2 — blank for now
    shotstack_api_key: str = ""     # Phase 3 — blank for now

    # ── Photo classifier (swappable provider) ─────────────────
    photo_classifier_provider: str = "anthropic"  # 'anthropic' | 'openai' | 'google'
    photo_classifier_model: str = "claude-haiku-4-5-20251001"
    openai_api_key: str = ""
    google_api_key: str = ""

    # ── Redis ─────────────────────────────────────────────────
    # Used for the job queue in Phase 2
    redis_url: str = "redis://localhost:6379/0"

    # ── Email (Resend) ────────────────────────────────────────────
    resend_api_key: str = ""

    # ── Video share links (step 3) ────────────────────────────────
    # Base URL for customer share links: {share_base_url}/v/<token>.
    # Prod: https://dealersorbit.com (Netlify proxies /v/* → the backend).
    # Dev: set SHARE_BASE_URL=http://localhost:8000 in .env (the backend serves /v
    # directly — there's no Netlify locally).
    share_base_url: str = "https://dealersorbit.com"

    # ── Failure-rate alerting (Part 3) ────────────────────────────
    # Fraction of generations that may fail in the trailing window before an
    # alert fires. Overridable via env ALERT_FAILURE_RATE_THRESHOLD.
    alert_failure_rate_threshold: float = 0.3
    # Don't alert on tiny samples — a 100% rate over 2 events isn't a signal.
    alert_min_sample_size: int = 5

    # ── Stripe ────────────────────────────────────────────────────
    stripe_secret_key: str
    stripe_webhook_secret: str
    stripe_price_pro: str = ''         # DealersOrbit Pro — price_1Tp7icIRLDxVTJpOSX7qGj9E
    stripe_price_elite: str = ''       # DealersOrbit Elite — price_1TbjrKIRLDxVTJpOfnhZjm80
    stripe_price_dealership: str = ''  # DealersOrbit Dealership — price_1TbjojIRLDxVTJpObCuDLuho
    # Practice add-on ($199/mo, step 4). OPTIONAL (default empty) so prod can't crash
    # at startup before the env var is set. When empty, POST /billing/checkout/practice
    # returns 503. Never add this to PRICE_MAP — 'practice' is not a plan.
    stripe_price_practice: str = ''    # DealersOrbit Practice add-on

    # ── Expo push (mobile app, phase 1) ───────────────────────────
    # Access token for Expo's "enhanced security for push" (sent as a Bearer header
    # to exp.host). OPTIONAL (default empty) so prod boots before it's set — when
    # empty, send_push() logs and skips, never crashes. Yoseph adds EXPO_ACCESS_TOKEN
    # to prod .env once Expo is configured (app phase 1, S3).
    expo_access_token: str = ""

    # ── CORS ──────────────────────────────────────────────────
    # Which frontend URLs are allowed to talk to this backend
    allowed_origins: list[str] = [
        "http://localhost:5173",                 # React dev server (dashboard local)
        "https://dealersorbit.com",              # marketing website (production)
        "https://admin.dealersorbit.com",        # admin dashboard (production)
        "https://dashboard.dealersorbit.com",    # manager dashboard (production)
    ]


@lru_cache
def get_settings() -> Settings:
    """

    Returns the Settings object.
    @lru_cache means it only reads the .env file once — not on every request.
    Import and call this anywhere you need a config value:

        from app.core.config import get_settings
        settings = get_settings()
        print(settings.app_name)
    """
    return Settings()
