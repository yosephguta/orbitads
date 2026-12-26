from __future__ import annotations
from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from sqlalchemy import Column, String, Text
from sqlmodel import Field, SQLModel


class JobStatus(str, Enum):
    PENDING           = "pending"
    VIN_DECODING      = "vin_decoding"
    SCRIPT_GENERATING = "script_generating"
    VOICE_CLONING     = "voice_cloning"
    ASSEMBLING        = "assembling"
    COMPLETED         = "completed"
    FAILED            = "failed"


class Job(SQLModel, table=True):
    __tablename__ = "jobs"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)

    # ── Input ─────────────────────────────────────────────────
    vin: Optional[str] = Field(default=None, max_length=17)
    listing_url: Optional[str] = Field(default=None, max_length=2048)
    theme: str = Field(max_length=100)
    custom_script: Optional[str] = Field(default=None, sa_column=Column(Text))

    # "slideshow" or "with_outro"
    video_type: str = Field(default="slideshow", max_length=50)

    # ID of the OutroVideo record to append (only used when video_type == "with_outro")
    outro_video_id: Optional[int] = Field(default=None, foreign_key="outro_videos.id")

    photos_s3_keys: Optional[str] = Field(default=None, sa_column=Column(Text))
    voice_s3_key: Optional[str] = Field(default=None, max_length=512)
    car_photo_urls: Optional[str] = Field(default=None, sa_column=Column(Text))
    price: Optional[str] = Field(default=None, max_length=50)
    # The dealership-inventory car this video is for (phase 2 S4). Set at POST /jobs
    # when the caller passes inventory_id, or auto-matched by (dealership_id, VIN) for
    # a dealership member's extension job. Old jobs stay NULL; not part of the pipeline.
    inventory_id: Optional[int] = Field(default=None, foreign_key="dealership_inventory.id")
    language: Optional[str] = Field(default='en', max_length=10)
    # Video orientation — vertical 9:16 (default) | horizontal 16:9. Set at
    # POST /jobs from the user's setting (NOT part of JobCreate), so old
    # extensions keep producing vertical.
    video_orientation: str = Field(
        default='vertical', max_length=10,
        sa_column_kwargs={'server_default': 'vertical'},
    )

    # ── Pipeline outputs ──────────────────────────────────────
    vehicle_data: Optional[str] = Field(default=None, sa_column=Column(Text))
    generated_script: Optional[str] = Field(default=None, sa_column=Column(Text))
    final_video_s3_key: Optional[str] = Field(default=None, max_length=512)
    final_video_url: Optional[str] = Field(default=None, max_length=2048)

    # ── Shotstack ─────────────────────────────────────────────
    shotstack_render_id: Optional[str] = Field(default=None, max_length=100)

    # ── Status ────────────────────────────────────────────────
    status: JobStatus = Field(default=JobStatus.PENDING, sa_column=Column(String(50)))
    error_message: Optional[str] = Field(default=None, sa_column=Column(Text))
    progress_pct: int = Field(default=0)

    # ── Timestamps ────────────────────────────────────────────
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)
    completed_at: Optional[datetime] = Field(default=None)

    # Once-guard for the mobile "video ready / video couldn't be made" push (app
    # phase 3). Claimed atomically (UPDATE … WHERE ready_push_sent_at IS NULL) so the
    # push fires exactly once even though a job reaches a terminal state via more than
    # one code path (webhook + pipeline final block). Old jobs stay NULL. Naive UTC.
    ready_push_sent_at: Optional[datetime] = Field(default=None)


class JobCreate(SQLModel):
    vin: Optional[str] = None
    listing_url: Optional[str] = None
    theme: str
    photos_s3_keys: Optional[str] = None
    voice_s3_key: Optional[str] = None
    car_photo_urls: Optional[str] = None
    video_type: str = "slideshow"
    outro_video_id: Optional[int] = None
    custom_script: Optional[str] = None
    price: Optional[str] = None
    language: Optional[str] = 'en'
    # Additive (phase 2 S4): when set, the backend fills VIN / price / listing URL
    # from this dealership-inventory car and rejects a sold car (422 CAR_SOLD). Old
    # extensions never send it — their jobs are instead auto-linked by VIN.
    inventory_id: Optional[int] = None


class JobRead(SQLModel):
    id: int
    status: JobStatus
    progress_pct: int
    theme: str
    video_type: str
    outro_video_id: Optional[int]
    vin: Optional[str]
    # Additive (phase 2 S4): the linked inventory car, or null. Old clients ignore it.
    inventory_id: Optional[int] = None
    vehicle_data: Optional[str]
    generated_script: Optional[str]
    final_video_url: Optional[str]
    # Additive (step 3): true when the final video has been deleted by the 90-day
    # S3 lifecycle, so final_video_url is null. Old extensions ignore it.
    video_expired: bool = False
    # Additive (app phase 3): a thumbnail for the app's Videos list — the first of the
    # job's car_photo_urls (the same photos the video was built from). None when the
    # job has no photos. Computed in _to_job_read; old clients ignore it.
    thumbnail_url: Optional[str] = None
    # Additive (app phase 3): per-video share status for the app's Videos list,
    # populated by the job-list/single-job handlers (one batched shares query), not by
    # _to_job_read. "not_shared" when the rep has never created a share for this job.
    share_status: str = "not_shared"      # not_shared | not_opened | opened | watched
    share_customer_name: Optional[str] = None   # the most-recent share's customer
    share_watch_count: int = 0
    share_open_count: int = 0
    last_shared_at: Optional[datetime] = None
    error_message: Optional[str]
    language: Optional[str]
    video_orientation: Optional[str]
    created_at: datetime
    updated_at: datetime
    completed_at: Optional[datetime]
