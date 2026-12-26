"""
Unit tests for app phase 3, session 1 (backend).

Covers:
  - Part 1: "video ready" push sent EXACTLY ONCE per job (the once-guard wins when a
            second completion path / retry fires); a failed job → the failure alert
            once; a share view → the alert with the right customer name + car; the
            receipts-recheck cron disables DeviceNotRegistered tokens.
  - Part 2: the effective-video-theme fallback (explicit default → most-used → family).

The Expo HTTP API and send_push are mocked — no real push is ever sent.

DB tests use an in-memory SQLite (StaticPool so every session shares one connection).
maybe_send_job_push / notify_share_event / recheck open their OWN session via
AsyncSessionLocal, which we monkeypatch to a maker on the same engine so they see the
rows the test created.

Run:  cd orbitads/backend && python -m pytest tests/test_app_p3.py -q
"""
import os
import sys
from datetime import datetime, timedelta

import pytest
import pytest_asyncio

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession as SQLModelAsyncSession

from app.models.user import User
from app.models.job import Job, JobStatus
from app.models.push_device import PushDevice
from app.models.push_receipt import PushReceipt
from app.models.video_share import VideoShare, VideoShareEvent
from app.models.ad_event import AdEvent
# Register FK-target tables in SQLModel.metadata so create_all() can resolve the
# foreign keys on the tables we DO create (we don't create these themselves).
from app.models.dealership import Dealership  # noqa: F401  (users/ad_events → dealerships)
from app.models.outro_video import OutroVideo  # noqa: F401  (jobs.outro_video_id)
from app.models.dealership_inventory import DealershipInventory  # noqa: F401  (jobs.inventory_id)
from app.models.listing import Listing  # noqa: F401  (ad_events.listing_id)
from app.services import push as push_svc
from app.services import push_receipts as pr_svc
from app.services import video_theme as vt
from app.services.share_notify import notify_share_event


# ═══════════════════════════════════════════════════════════════
# DB fixture — all tables these tests touch
# ═══════════════════════════════════════════════════════════════
@pytest_asyncio.fixture
async def session():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda c: SQLModel.metadata.create_all(
                c,
                tables=[
                    User.__table__, Job.__table__, PushDevice.__table__,
                    PushReceipt.__table__, VideoShare.__table__,
                    VideoShareEvent.__table__, AdEvent.__table__,
                ],
            )
        )
    maker = async_sessionmaker(engine, class_=SQLModelAsyncSession, expire_on_commit=False)
    async with maker() as s:
        s._test_maker = maker  # stash for tests that need their own session
        yield s
    await engine.dispose()


async def _mk_user(session, email="p3@example.com") -> User:
    u = User(email=email, full_name="P3 Test", hashed_password="x")
    session.add(u)
    await session.commit()
    await session.refresh(u)
    return u


async def _mk_job(session, user_id, status=JobStatus.COMPLETED, vehicle_data=None) -> Job:
    import json
    j = Job(
        user_id=user_id, theme="family", status=status,
        vehicle_data=json.dumps(vehicle_data) if vehicle_data else None,
        final_video_s3_key="videos/abc/final_ad.mp4",
        completed_at=datetime.utcnow(),
    )
    session.add(j)
    await session.commit()
    await session.refresh(j)
    return j


class _SentRecorder:
    """Stand-in for send_push that records calls instead of hitting Expo."""
    def __init__(self):
        self.calls = []

    async def __call__(self, user_ids, title, body, data=None):
        self.calls.append({"user_ids": list(user_ids), "title": title,
                           "body": body, "data": data or {}})
        return [{"status": "ok"}]


def _patch_db(monkeypatch, session):
    import app.core.database as db
    monkeypatch.setattr(db, "AsyncSessionLocal", session._test_maker, raising=False)


# ═══════════════════════════════════════════════════════════════
# Part 1 — "video ready" / "video failed" push: exactly once
# ═══════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_ready_push_sent_once(session, monkeypatch):
    _patch_db(monkeypatch, session)
    rec = _SentRecorder()
    monkeypatch.setattr(push_svc, "send_push", rec)

    u = await _mk_user(session)
    j = await _mk_job(session, u.id, vehicle_data={"year": 2026, "make": "kia",
                                                   "model": "K4", "trim": "EX"})

    first = await push_svc.maybe_send_job_push(j.id, "ready")
    second = await push_svc.maybe_send_job_push(j.id, "ready")   # second path / retry

    assert first is True and second is False
    assert len(rec.calls) == 1                      # EXACTLY once
    call = rec.calls[0]
    assert call["user_ids"] == [u.id]
    assert call["data"] == {"type": "video_ready", "job_id": j.id}
    assert "2026 Kia K4 EX" in call["body"]         # car title in the body
    # the guard column was claimed
    await session.refresh(j)
    assert j.ready_push_sent_at is not None


@pytest.mark.asyncio
async def test_failed_push_sent_once(session, monkeypatch):
    _patch_db(monkeypatch, session)
    rec = _SentRecorder()
    monkeypatch.setattr(push_svc, "send_push", rec)

    u = await _mk_user(session)
    j = await _mk_job(session, u.id, status=JobStatus.FAILED)

    first = await push_svc.maybe_send_job_push(j.id, "failed")
    second = await push_svc.maybe_send_job_push(j.id, "failed")

    assert first is True and second is False
    assert len(rec.calls) == 1
    assert rec.calls[0]["data"]["type"] == "video_failed"
    assert "couldn't be made" in rec.calls[0]["body"]


@pytest.mark.asyncio
async def test_ready_then_failed_only_first_wins(session, monkeypatch):
    # If two different terminal paths race (e.g. the webhook FAILED → pipeline stray
    # COMPLETED quirk), the guard ensures only the FIRST sends — no double push.
    _patch_db(monkeypatch, session)
    rec = _SentRecorder()
    monkeypatch.setattr(push_svc, "send_push", rec)

    u = await _mk_user(session)
    j = await _mk_job(session, u.id, status=JobStatus.FAILED)

    assert await push_svc.maybe_send_job_push(j.id, "failed") is True
    assert await push_svc.maybe_send_job_push(j.id, "ready") is False
    assert len(rec.calls) == 1
    assert rec.calls[0]["data"]["type"] == "video_failed"


# ═══════════════════════════════════════════════════════════════
# Part 1 — share-view alert (right name + car), "watched supersedes opened"
# ═══════════════════════════════════════════════════════════════
async def _mk_share(session, user_id, job_id, customer="Maria"):
    now = datetime.utcnow()
    s = VideoShare(token="tok" + str(job_id), job_id=job_id, user_id=user_id,
                   customer_name=customer, expires_at=now + timedelta(days=14))
    session.add(s)
    await session.commit()
    await session.refresh(s)
    return s


@pytest.mark.asyncio
async def test_share_watched_pushes_with_name_and_car(session, monkeypatch):
    _patch_db(monkeypatch, session)
    rec = _SentRecorder()
    monkeypatch.setattr(push_svc, "send_push", rec)

    u = await _mk_user(session)
    j = await _mk_job(session, u.id, vehicle_data={"year": 2026, "make": "Kia",
                                                   "model": "K4", "trim": "EX"})
    sh = await _mk_share(session, u.id, j.id, customer="Maria")
    ev = VideoShareEvent(share_id=sh.id, event_type="watched", viewer_id="v1")
    session.add(ev)
    await session.commit()
    await session.refresh(ev)

    await notify_share_event(ev)

    assert len(rec.calls) == 1
    call = rec.calls[0]
    assert call["user_ids"] == [u.id]
    assert call["data"] == {"type": "share_view", "share_id": ev.share_id, "job_id": j.id}
    assert "Maria" in call["body"] and "watched" in call["body"]
    assert "2026 Kia K4 EX" in call["body"]


@pytest.mark.asyncio
async def test_share_opened_suppressed_when_already_watched(session, monkeypatch):
    _patch_db(monkeypatch, session)
    rec = _SentRecorder()
    monkeypatch.setattr(push_svc, "send_push", rec)

    u = await _mk_user(session)
    j = await _mk_job(session, u.id)
    sh = await _mk_share(session, u.id, j.id)
    # same viewer already watched
    session.add(VideoShareEvent(share_id=sh.id, event_type="watched", viewer_id="v1"))
    await session.commit()
    opened = VideoShareEvent(share_id=sh.id, event_type="opened", viewer_id="v1")
    session.add(opened)
    await session.commit()
    await session.refresh(opened)

    await notify_share_event(opened)
    assert len(rec.calls) == 0          # suppressed — watched supersedes opened


@pytest.mark.asyncio
async def test_share_opened_pushes_when_no_watch(session, monkeypatch):
    _patch_db(monkeypatch, session)
    rec = _SentRecorder()
    monkeypatch.setattr(push_svc, "send_push", rec)

    u = await _mk_user(session)
    j = await _mk_job(session, u.id)
    sh = await _mk_share(session, u.id, j.id, customer="Sam")
    opened = VideoShareEvent(share_id=sh.id, event_type="opened", viewer_id="v9")
    session.add(opened)
    await session.commit()
    await session.refresh(opened)

    await notify_share_event(opened)
    assert len(rec.calls) == 1
    assert "Sam" in rec.calls[0]["body"] and "opened" in rec.calls[0]["body"]


# ═══════════════════════════════════════════════════════════════
# Part 1 — receipts recheck cron disables dead tokens
# ═══════════════════════════════════════════════════════════════
class _FakeResp:
    def __init__(self, data, success=True):
        self._data, self.is_success = data, success

    def json(self):
        return self._data


class _FakeReceiptClient:
    def __init__(self, receipt_data):
        self.receipt_data = receipt_data

    def __call__(self, *a, **k):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, headers=None, json=None):
        return _FakeResp(self.receipt_data)


@pytest.mark.asyncio
async def test_receipts_recheck_disables_dead_token(session, monkeypatch):
    _patch_db(monkeypatch, session)

    class _S:
        expo_access_token = "test-token"
    monkeypatch.setattr(pr_svc, "get_settings", lambda: _S())

    u = await _mk_user(session)
    # a live device + a pending receipt for its token, old enough to be rechecked
    session.add(PushDevice(user_id=u.id, expo_push_token="ExponentPushToken[DEAD]", platform="ios"))
    old = datetime.utcnow() - timedelta(minutes=5)
    session.add(PushReceipt(ticket_id="tk1", expo_push_token="ExponentPushToken[DEAD]",
                            created_at=old))
    await session.commit()

    monkeypatch.setattr(pr_svc.httpx, "AsyncClient", _FakeReceiptClient(
        {"data": {"tk1": {"status": "error", "details": {"error": "DeviceNotRegistered"}}}}
    ))

    out = await pr_svc.recheck_pending_receipts()
    assert out["pending"] == 1 and out["checked"] == 1 and out["disabled"] == 1

    dev = (await session.exec(select(PushDevice).where(
        PushDevice.expo_push_token == "ExponentPushToken[DEAD]"))).first()
    assert dev.disabled_at is not None
    rc = (await session.exec(select(PushReceipt).where(PushReceipt.ticket_id == "tk1"))).first()
    assert rc.checked_at is not None     # resolved → cron won't re-poll it


@pytest.mark.asyncio
async def test_receipts_recheck_skips_too_young(session, monkeypatch):
    _patch_db(monkeypatch, session)

    class _S:
        expo_access_token = "test-token"
    monkeypatch.setattr(pr_svc, "get_settings", lambda: _S())

    u = await _mk_user(session)
    # created just now → younger than MIN_AGE_SECONDS → not polled this run
    session.add(PushReceipt(ticket_id="fresh", expo_push_token="t"))
    await session.commit()

    out = await pr_svc.recheck_pending_receipts()
    assert out["pending"] == 0


# ═══════════════════════════════════════════════════════════════
# Part 2 — effective video theme fallback
# ═══════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_theme_explicit_default_wins(session):
    u = await _mk_user(session)
    u.default_video_theme = "luxury"
    session.add(u)
    await session.commit()
    assert await vt.resolve_effective_theme(session, u) == "luxury"


@pytest.mark.asyncio
async def test_theme_invalid_default_falls_through(session):
    u = await _mk_user(session)
    u.default_video_theme = "not-a-theme"
    session.add(u)
    await session.commit()
    # no ad_events → family
    assert await vt.resolve_effective_theme(session, u) == "family"


@pytest.mark.asyncio
async def test_theme_most_used_ignores_custom(session):
    u = await _mk_user(session)
    # 3 custom (not a standard theme) + 2 sporty → sporty wins (custom skipped)
    for _ in range(3):
        session.add(AdEvent(user_id=u.id, event_type="generated", theme_used="custom"))
    for _ in range(2):
        session.add(AdEvent(user_id=u.id, event_type="generated", theme_used="sporty"))
    await session.commit()
    assert await vt.most_used_theme(session, u.id) == "sporty"
    assert await vt.resolve_effective_theme(session, u) == "sporty"


@pytest.mark.asyncio
async def test_theme_defaults_to_family(session):
    u = await _mk_user(session)
    assert await vt.resolve_effective_theme(session, u) == "family"
