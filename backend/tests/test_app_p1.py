"""
Unit tests for app phase 1, session 1 (backend).

Covers:
  - Part 1: _case_make / _inv_title make-casing (BMW/GMC/RAM not mangled).
  - Part 2: refresh-token rotation + reuse detection (chain revoke) + revoke-all.
  - Part 3: push-device upsert/reassign, and send_push disabling a token that comes
            back DeviceNotRegistered (ticket AND receipt). The Expo HTTP API is
            mocked — no real push is ever sent.

DB tests use an in-memory SQLite (StaticPool so every session shares one connection).
SQLite FK enforcement is off by default, so the users→dealerships FK on the User
table doesn't require creating the whole schema — only the 3 tables under test.

Run:  cd orbitads/backend && python -m pytest tests/test_app_p1.py -q
"""
import os
import sys

import pytest
import pytest_asyncio

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession as SQLModelAsyncSession

from app.models.user import User
from app.models.app_refresh_token import AppRefreshToken
from app.models.push_device import PushDevice
from app.services.dealership_insights import _case_make, _inv_title
from app.services import refresh_token as rt
from app.services import push as push_svc


# ═══════════════════════════════════════════════════════════════
# Part 1 — make casing (pure functions, no DB)
# ═══════════════════════════════════════════════════════════════
class FakeInv:
    def __init__(self, year, make, model, trim, vin=None):
        self.year, self.make, self.model, self.trim, self.vin = year, make, model, trim, vin


def test_case_make_allcaps_stored_uppercase_preserved():
    # A correctly-stored all-caps brand must NOT become Title-case (the bug).
    for m in ("BMW", "GMC", "RAM", "MINI", "FIAT"):
        assert _case_make(m) == m


def test_case_make_lowercase_allcaps_brands_uppercased():
    assert _case_make("bmw") == "BMW"
    assert _case_make("gmc") == "GMC"
    assert _case_make("ram") == "RAM"
    assert _case_make("mini") == "MINI"
    assert _case_make("fiat") == "FIAT"


def test_case_make_lowercase_ordinary_brand_titlecased():
    assert _case_make("kia") == "Kia"
    assert _case_make("chevrolet") == "Chevrolet"
    assert _case_make("mercedes-benz") == "Mercedes-Benz"


def test_case_make_mixed_case_left_as_stored():
    # Any capital present → trusted exactly (never downcased).
    assert _case_make("Kia") == "Kia"
    assert _case_make("McLaren") == "McLaren"
    assert _case_make("Alfa Romeo") == "Alfa Romeo"


def test_case_make_empty_and_whitespace():
    assert _case_make("") == ""
    assert _case_make(None) == ""
    assert _case_make("  bmw  ") == "BMW"


def test_inv_title_bmw_not_mangled():
    inv = FakeInv(2023, "BMW", "X5", "xDrive40i")
    assert _inv_title(inv) == "2023 BMW X5 xDrive40i"


def test_inv_title_lowercase_gmc_uppercased():
    inv = FakeInv(2022, "gmc", "Sierra 1500", "Denali")
    assert _inv_title(inv) == "2022 GMC Sierra 1500 Denali"


# ═══════════════════════════════════════════════════════════════
# DB fixture (in-memory SQLite, shared connection)
# ═══════════════════════════════════════════════════════════════
@pytest_asyncio.fixture
async def session():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        # Only the 3 tables under test; SQLite won't enforce the users→dealerships FK.
        await conn.run_sync(
            lambda c: SQLModel.metadata.create_all(
                c, tables=[User.__table__, AppRefreshToken.__table__, PushDevice.__table__]
            )
        )
    maker = async_sessionmaker(engine, class_=SQLModelAsyncSession, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


async def _mk_user(session, email="rt-test@example.com") -> User:
    u = User(email=email, full_name="RT Test", hashed_password="x")
    session.add(u)
    await session.commit()
    await session.refresh(u)
    return u


# ═══════════════════════════════════════════════════════════════
# Part 2 — refresh rotation + reuse detection
# ═══════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_issue_stores_hash_not_raw(session):
    u = await _mk_user(session)
    raw, row = await rt.issue_refresh_token(session, u.id, "iPhone")
    assert row.token_hash == rt._hash_token(raw)
    assert row.token_hash != raw          # never the raw token
    assert row.device_label == "iPhone"
    assert row.revoked_at is None and row.replaced_by_id is None


@pytest.mark.asyncio
async def test_rotate_issues_new_and_links(session):
    u = await _mk_user(session)
    raw1, row1 = await rt.issue_refresh_token(session, u.id)
    result, reason = await rt.rotate_refresh_token(session, raw1)
    assert reason == "ok"
    user_id, raw2, row2 = result
    assert user_id == u.id
    assert raw2 != raw1
    # old row is now consumed (replaced) and points at the new one
    await session.refresh(row1)
    assert row1.replaced_by_id == row2.id
    assert row1.last_used_at is not None


@pytest.mark.asyncio
async def test_reuse_of_rotated_token_revokes_chain(session):
    u = await _mk_user(session)
    raw1, row1 = await rt.issue_refresh_token(session, u.id)
    (_, raw2, row2), _ = await rt.rotate_refresh_token(session, raw1)
    # Reuse raw1 (already rotated) → reuse detected, whole chain revoked.
    result, reason = await rt.rotate_refresh_token(session, raw1)
    assert result is None and reason == "reuse"
    # The still-live rotated token (raw2) must now be dead too.
    result2, reason2 = await rt.rotate_refresh_token(session, raw2)
    assert result2 is None and reason2 == "revoked"


@pytest.mark.asyncio
async def test_unknown_token(session):
    result, reason = await rt.rotate_refresh_token(session, "not-a-real-token")
    assert result is None and reason == "not_found"


@pytest.mark.asyncio
async def test_revoke_single_and_all(session):
    u = await _mk_user(session)
    raw1, _ = await rt.issue_refresh_token(session, u.id)
    raw2, _ = await rt.issue_refresh_token(session, u.id)
    assert await rt.revoke_refresh_token(session, raw1) is True
    # revoking again is a no-op
    assert await rt.revoke_refresh_token(session, raw1) is False
    # raw2 still live → revoke_all catches it
    n = await rt.revoke_all_for_user(session, u.id)
    assert n == 1
    # rotating either now fails
    r1, _ = await rt.rotate_refresh_token(session, raw1)
    r2, _ = await rt.rotate_refresh_token(session, raw2)
    assert r1 is None and r2 is None


# ═══════════════════════════════════════════════════════════════
# Part 3 — push device upsert/reassign (call the route handler directly)
# ═══════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_push_upsert_and_reassign(session):
    from app.api.routes.devices import register_push_token, PushTokenBody

    u1 = await _mk_user(session, "owner1@example.com")
    u2 = await _mk_user(session, "owner2@example.com")
    TOKEN = "ExponentPushToken[AAA]"

    # First registration → creates a row for u1.
    out = await register_push_token(PushTokenBody(token=TOKEN, platform="ios", app_version="1.0.0"), u1, session)
    assert out["registered"] is True
    rows = (await session.exec(select(PushDevice).where(PushDevice.expo_push_token == TOKEN))).all()
    assert len(rows) == 1 and rows[0].user_id == u1.id

    # Same token, different user (shared phone / new login) → reassigned, not duplicated.
    out2 = await register_push_token(PushTokenBody(token=TOKEN, platform="android", app_version="1.1.0"), u2, session)
    rows = (await session.exec(select(PushDevice).where(PushDevice.expo_push_token == TOKEN))).all()
    assert len(rows) == 1
    assert rows[0].user_id == u2.id
    assert rows[0].platform == "android"
    assert rows[0].disabled_at is None


@pytest.mark.asyncio
async def test_push_reupsert_reenables_disabled(session):
    from app.api.routes.devices import register_push_token, PushTokenBody
    from datetime import datetime

    u = await _mk_user(session)
    TOKEN = "ExponentPushToken[BBB]"
    await register_push_token(PushTokenBody(token=TOKEN, platform="ios"), u, session)
    # Simulate it being disabled (DeviceNotRegistered)
    row = (await session.exec(select(PushDevice).where(PushDevice.expo_push_token == TOKEN))).first()
    row.disabled_at = datetime.utcnow()
    session.add(row); await session.commit()
    # Re-register → re-enabled.
    await register_push_token(PushTokenBody(token=TOKEN, platform="ios"), u, session)
    row = (await session.exec(select(PushDevice).where(PushDevice.expo_push_token == TOKEN))).first()
    assert row.disabled_at is None


# ═══════════════════════════════════════════════════════════════
# Part 3 — send_push disables DeviceNotRegistered (Expo API mocked)
# ═══════════════════════════════════════════════════════════════
class _FakeResp:
    def __init__(self, data, success=True):
        self._data = data
        self.is_success = success

    def json(self):
        return self._data


class _FakeClientFactory:
    """Returns an async-context-manager client whose .post serves canned send +
    receipt payloads based on the URL."""
    def __init__(self, send_data, receipt_data):
        self.send_data = send_data
        self.receipt_data = receipt_data

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, headers=None, json=None):
        if url == push_svc.EXPO_RECEIPTS_URL:
            return _FakeResp(self.receipt_data)
        return _FakeResp(self.send_data)


async def _seed_device(session, user_id, token, platform="ios"):
    d = PushDevice(user_id=user_id, expo_push_token=token, platform=platform)
    session.add(d)
    await session.commit()


def _patch_push(monkeypatch, maker):
    """Point send_push's lazily-imported session factory + settings + usage log at
    the test rig, so it runs entirely against the in-memory DB with no network."""
    import app.core.database as db
    monkeypatch.setattr(db, "AsyncSessionLocal", maker, raising=False)

    class _S:
        expo_access_token = "test-token"
    monkeypatch.setattr(push_svc, "get_settings", lambda: _S())

    async def _noop(*a, **k):
        return None
    monkeypatch.setattr(push_svc, "record_api_usage", _noop)


@pytest.mark.asyncio
async def test_send_push_disables_on_ticket_device_not_registered(session, monkeypatch):
    maker = async_sessionmaker(session.bind, class_=SQLModelAsyncSession, expire_on_commit=False)
    u = await _mk_user(session)
    await _seed_device(session, u.id, "ExponentPushToken[DEAD]")

    _patch_push(monkeypatch, maker)
    monkeypatch.setattr(
        push_svc.httpx, "AsyncClient",
        _FakeClientFactory(
            send_data={"data": [{"status": "error", "message": "dead",
                                 "details": {"error": "DeviceNotRegistered"}}]},
            receipt_data={"data": {}},
        ),
    )

    results = await push_svc.send_push([u.id], "T", "B", {"x": 1})
    assert results and results[0]["status"] == "error"
    row = (await session.exec(select(PushDevice).where(
        PushDevice.expo_push_token == "ExponentPushToken[DEAD]"))).first()
    assert row.disabled_at is not None   # disabled by the ticket error


@pytest.mark.asyncio
async def test_send_push_disables_on_receipt_device_not_registered(session, monkeypatch):
    maker = async_sessionmaker(session.bind, class_=SQLModelAsyncSession, expire_on_commit=False)
    u = await _mk_user(session)
    await _seed_device(session, u.id, "ExponentPushToken[OKTHENDEAD]")

    _patch_push(monkeypatch, maker)
    # Ticket says OK (id t1) but the receipt says DeviceNotRegistered.
    monkeypatch.setattr(
        push_svc.httpx, "AsyncClient",
        _FakeClientFactory(
            send_data={"data": [{"status": "ok", "id": "t1"}]},
            receipt_data={"data": {"t1": {"status": "error",
                                          "details": {"error": "DeviceNotRegistered"}}}},
        ),
    )

    results = await push_svc.send_push([u.id], "T", "B")
    assert results and results[0]["status"] == "ok"   # ticket was ok
    row = (await session.exec(select(PushDevice).where(
        PushDevice.expo_push_token == "ExponentPushToken[OKTHENDEAD]"))).first()
    assert row.disabled_at is not None   # disabled by the receipt error


@pytest.mark.asyncio
async def test_send_push_skips_when_no_access_token(session, monkeypatch):
    maker = async_sessionmaker(session.bind, class_=SQLModelAsyncSession, expire_on_commit=False)
    u = await _mk_user(session)
    await _seed_device(session, u.id, "ExponentPushToken[SKIP]")

    import app.core.database as db
    monkeypatch.setattr(db, "AsyncSessionLocal", maker, raising=False)

    class _S:
        expo_access_token = ""   # not configured
    monkeypatch.setattr(push_svc, "get_settings", lambda: _S())

    results = await push_svc.send_push([u.id], "T", "B")
    assert results and all(r["status"] == "skipped" for r in results)
    row = (await session.exec(select(PushDevice).where(
        PushDevice.expo_push_token == "ExponentPushToken[SKIP]"))).first()
    assert row.disabled_at is None   # nothing sent, nothing disabled
