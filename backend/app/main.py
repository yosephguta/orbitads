from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from app.core.config import get_settings
from app.core.database import create_db_and_tables
from app.core.rate_limit import limiter
settings = get_settings()

@asynccontextmanager
async def lifespan(app: FastAPI):
    if settings.environment == "development":
        await create_db_and_tables()
    yield

app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    docs_url="/docs" if settings.debug else None,
    redoc_url="/redoc" if settings.debug else None,
    lifespan=lifespan,
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

from app.models.ad_event import AdEvent  # noqa — ensures table is created
from app.models.api_usage import ApiUsage  # noqa — ensures table is created
from app.models.dealership import Dealership  # noqa — ensures table is created
from app.models.inventory_import import InventoryImport  # noqa — ensures table is created (before dealership_inventory FK)
from app.models.dealership_inventory import DealershipInventory  # noqa — ensures table is created
from app.models.inventory_highlights import InventoryHighlights  # noqa — ensures table is created
from app.models.price_label_rule import DealershipPriceLabelRule  # noqa — ensures table is created
from app.models.inventory_csv_mapping import InventoryCsvMapping  # noqa — ensures table is created
from app.models.dealer_platform import DealerPlatform  # noqa — ensures table is created
from app.models.dealer_platform_domain import DealerPlatformDomain  # noqa — ensures table is created
from app.models.blocked_photo_host import BlockedPhotoHost  # noqa — ensures table is created
from app.models.saved_script import SavedScript  # noqa — ensures table is created
from app.models.photo_classification_cache import PhotoClassificationCache  # noqa — ensures table is created
from app.models.video_share import VideoShare, VideoShareEvent, PendingOpenedPush  # noqa — ensures tables are created
from app.models.appointment_prep import AppointmentPrep  # noqa — ensures table is created (before practice FK)
from app.models.practice import PracticeSession, PracticeTurn  # noqa — ensures tables are created
from app.models.dealership_activity import DealershipActivityEvent  # noqa — ensures table is created
from app.models.app_refresh_token import AppRefreshToken  # noqa — ensures table is created
from app.models.push_device import PushDevice  # noqa — ensures table is created
from app.models.push_receipt import PushReceipt  # noqa — ensures table is created
from app.api.routes import auth, jobs, uploads, photos, listings, billing, outros, inventory, shares, share_page
from app.api.routes import practice, appointment_preps, activity, devices
from app.api.routes import inventory_imports
from app.api.routes.dealer_configs import router as dealer_configs_router
from app.api.routes.saved_scripts import router as saved_scripts_router
from app.api.routes.admin import router as admin_router
from app.api.routes.manager import router as manager_router
app.include_router(auth.router,           prefix="/api/v1")
app.include_router(uploads.router,        prefix="/api/v1")
app.include_router(jobs.router,           prefix="/api/v1")
app.include_router(jobs.webhook_router,   prefix="/api/v1")  # no auth — called by Shotstack
app.include_router(photos.router,         prefix="/api/v1")
app.include_router(listings.router,       prefix="/api/v1")
app.include_router(billing.router,        prefix="/api/v1")
app.include_router(outros.router,         prefix="/api/v1")
# Phase-2 manager inventory routes BEFORE inventory.router so literal paths
# (/imports, /price-labels, /csv/*) win over inventory's /{inventory_id}.
app.include_router(inventory_imports.router,       prefix="/api/v1")
app.include_router(inventory_imports.admin_router, prefix="/api/v1")
app.include_router(inventory.router,       prefix="/api/v1")
app.include_router(dealer_configs_router, prefix="/api/v1")
app.include_router(saved_scripts_router,  prefix="/api/v1")
app.include_router(admin_router,          prefix="/api/v1")
app.include_router(manager_router,        prefix="/api/v1")
app.include_router(shares.router,         prefix="/api/v1")  # /api/v1/shares/*
app.include_router(practice.router,        prefix="/api/v1")  # /api/v1/practice/*
app.include_router(appointment_preps.router, prefix="/api/v1")  # /api/v1/appointment-preps/*
app.include_router(activity.router,        prefix="/api/v1")  # /api/v1/dealership/activity
app.include_router(devices.router,         prefix="/api/v1")  # /api/v1/devices/* (mobile app)
app.include_router(share_page.router)                        # public /v/* at root (no auth)

@app.get("/health", tags=["infra"])
async def health():
    return {"status": "ok", "version": settings.app_version}
