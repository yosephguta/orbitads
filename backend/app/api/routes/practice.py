"""
Sales-practice endpoints (step 4).

prefix: /practice  (mounted under /api/v1)
  POST   /practice/sessions              start a session (customer opens)
  POST   /practice/sessions/{id}/turns   rep sends a message, customer replies
  POST   /practice/sessions/{id}/tts     TTS audio for a customer turn (cached)
  POST   /practice/sessions/{id}/end     score the session (Sonnet), idempotent
  GET    /practice/sessions?limit=       the rep's own history
  GET    /practice/sessions/{id}         one session + transcript (owner only)

Every route is behind require_dealership_member and scoped to the caller — a
session belongs to one user; managers get 404 on another rep's session here
(dashboard visibility comes later via its own route).

No slowapi limits in this file (Annotated deps are fine; the rate-limited
client-event endpoint lives in activity.py and follows bugs #70/#71). Naive UTC
everywhere (bug #24); strip tzinfo before date math on DB reads (bug #54).
"""
import asyncio
import json
from datetime import datetime
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.database import get_session
from app.core.dealership_access import require_dealership_member
from app.models.appointment_prep import AppointmentPrep
from app.models.dealership_inventory import DealershipInventory
from app.models.practice import PracticeSession, PracticeTurn
from app.services import practice as P
from app.services import s3
from app.services.activity_log import log_activity
from app.services.appointment_prep import appointment_context_from_prep
from app.services.practice_access import resolve_practice_access
from app.services.voice_clone import text_to_speech

router = APIRouter(prefix="/practice", tags=["practice"])


# ── Request shapes ────────────────────────────────────────────
class SessionCreate(BaseModel):
    scenario: str
    # Optional so "Practice this appointment" can POST {scenario:'appointment',
    # prep_id} without a difficulty — defaults to medium.
    difficulty: Optional[str] = "medium"
    inventory_id: Optional[int] = None
    prep_id: Optional[int] = None


class TurnIn(BaseModel):
    text: str
    input_mode: Optional[str] = None  # typed | voice | None


class TtsIn(BaseModel):
    turn_idx: int


# ── Helpers ───────────────────────────────────────────────────
def _strip(dt):
    if dt is not None and dt.tzinfo is not None:
        return dt.replace(tzinfo=None)
    return dt


def _limits() -> dict:
    return {"max_rep_turns": P.MAX_REP_TURNS, "max_minutes": P.MAX_SESSION_MINUTES}


async def _get_owned_session(db: AsyncSession, sid: int, user) -> PracticeSession:
    sess = await db.get(PracticeSession, sid)
    if not sess or sess.user_id != user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return sess


async def _load_car(db: AsyncSession, inventory_id: Optional[int], dealership_id: int):
    if inventory_id is None:
        return None
    row = await db.get(DealershipInventory, inventory_id)
    if not row or row.dealership_id != dealership_id:
        return None
    return row


def _prep_inventory_ids(prep: AppointmentPrep) -> List[int]:
    if not prep or not prep.inventory_ids_json:
        return []
    try:
        ids = json.loads(prep.inventory_ids_json)
        return [int(i) for i in ids if isinstance(i, (int, str))][:3]
    except (ValueError, TypeError):
        return []


async def _rebuild_system(db: AsyncSession, sess: PracticeSession) -> str:
    """Rebuild the customer system prompt from the session's fields (not stored)."""
    row = await _load_car(db, sess.inventory_id, sess.dealership_id)
    car_context, dq = P.build_car_context(row)
    appt_ctx = None
    if sess.scenario == "appointment" and sess.prep_id:
        prep = await db.get(AppointmentPrep, sess.prep_id)
        if prep and prep.dealership_id == sess.dealership_id:
            prep_rows = []
            for iid in _prep_inventory_ids(prep):
                r = await _load_car(db, iid, sess.dealership_id)
                if r:
                    prep_rows.append(r)
            appt_ctx = appointment_context_from_prep(prep, prep_rows)
    return P.build_customer_system(
        sess.scenario, sess.difficulty, sess.language, car_context, dq, appt_ctx
    )


async def _car_context_for(db: AsyncSession, sess: PracticeSession) -> str:
    row = await _load_car(db, sess.inventory_id, sess.dealership_id)
    car_context, _ = P.build_car_context(row)
    return car_context


async def _turns(db: AsyncSession, sid: int) -> List[PracticeTurn]:
    return (await db.exec(
        select(PracticeTurn).where(PracticeTurn.session_id == sid).order_by(PracticeTurn.idx)
    )).all()


def _elapsed_minutes(sess: PracticeSession, now: datetime) -> float:
    start = _strip(sess.first_message_at) or _strip(sess.started_at)
    if start is None:
        return 0.0
    return (now - start).total_seconds() / 60.0


def _scores_payload(sess: PracticeSession) -> dict:
    scores = json.loads(sess.scores_json) if sess.scores_json else None
    tips = json.loads(sess.tips_json) if sess.tips_json else []
    overall = scores.get("overall") if isinstance(scores, dict) else None
    return {"scores": scores, "overall": overall, "tips": tips, "summary": sess.summary}


# ── POST /sessions ─────────────────────────────────────────────
@router.post("/sessions")
async def create_session(
    payload: SessionCreate,
    current_user=Depends(require_dealership_member),
    session: Annotated[AsyncSession, Depends(get_session)] = None,
):
    scenario = (payload.scenario or "").strip()
    difficulty = (payload.difficulty or "medium").strip()
    if scenario not in P.VALID_SCENARIOS:
        raise HTTPException(422, detail=f"Unknown scenario '{scenario}'.")
    if difficulty not in P.VALID_DIFFICULTIES:
        raise HTTPException(422, detail=f"Unknown difficulty '{difficulty}'.")

    # Entitlement gate — authoritative (extension gate is UX only).
    access = await resolve_practice_access(current_user, session)
    if not access["can_start"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": access["reason"] or "PRACTICE_REQUIRES_ADDON", **access},
        )

    # Resolve the car + prep.
    prep = None
    inventory_id = payload.inventory_id
    if scenario == "appointment":
        if payload.prep_id is None:
            raise HTTPException(422, detail="prep_id is required for the appointment scenario.")
        prep = await session.get(AppointmentPrep, payload.prep_id)
        if not prep or prep.dealership_id != current_user.dealership_id:
            raise HTTPException(404, detail="Appointment prep not found.")
        if inventory_id is None:
            ids = _prep_inventory_ids(prep)
            inventory_id = ids[0] if ids else None
    else:
        if inventory_id is None:
            raise HTTPException(422, detail="inventory_id is required.")

    row = await _load_car(session, inventory_id, current_user.dealership_id)
    if inventory_id is not None and row is None:
        raise HTTPException(404, detail="Inventory item not found.")
    # A sold car can't be practiced (phase 2) — the picker hides them, but reject
    # here too (a prep's car may have sold since).
    if row is not None and row.status != "active":
        raise HTTPException(422, detail={"code": "CAR_SOLD"})

    language = current_user.highlights_language if current_user.highlights_language in ("en", "es") else "en"
    car_context, dq = P.build_car_context(row)
    appt_ctx = appointment_context_from_prep(prep, [row] if row else []) if scenario == "appointment" else None
    system = P.build_customer_system(scenario, difficulty, language, car_context, dq, appt_ctx)

    # The AI customer opens — generate BEFORE creating the row so a Claude failure
    # doesn't leave an empty session.
    try:
        opening, cost = await P.generate_opening(system, current_user.id)
    except P.PracticeUnavailable:
        raise HTTPException(502, detail={"code": "PRACTICE_UNAVAILABLE"})

    # Only one active session per user — abandon any existing active one.
    now = datetime.utcnow()
    existing_active = (await session.exec(
        select(PracticeSession).where(
            PracticeSession.user_id == current_user.id,
            PracticeSession.status == "active",
        )
    )).all()
    for old in existing_active:
        old.status = "abandoned"
        old.ended_at = now
        session.add(old)

    sess = PracticeSession(
        user_id=current_user.id,
        dealership_id=current_user.dealership_id,
        inventory_id=inventory_id,
        prep_id=payload.prep_id if scenario == "appointment" else None,
        scenario=scenario,
        difficulty=difficulty,
        language=language,
        status="active",
        counted=False,
        rep_turns=0,
        started_at=now,
        created_at=now,
        cost_usd=P.to_decimal(cost),
    )
    session.add(sess)
    await session.commit()
    await session.refresh(sess)

    session.add(PracticeTurn(
        session_id=sess.id, idx=0, role="customer", text=opening, input_mode=None, created_at=now,
    ))
    await session.commit()

    await log_activity(
        current_user, "practice_started", inventory_id=inventory_id, ref_id=sess.id,
        meta={"scenario": scenario, "difficulty": difficulty, "language": language},
    )

    return {
        "session_id": sess.id,
        "opening": {"text": opening, "idx": 0},
        "scenario": scenario,
        "difficulty": difficulty,
        "language": language,
        "voice_id": P.pick_voice(language, sess.id),
        "limits": _limits(),
    }


# ── POST /sessions/{id}/turns ──────────────────────────────────
@router.post("/sessions/{sid}/turns")
async def send_turn(
    sid: int,
    payload: TurnIn,
    current_user=Depends(require_dealership_member),
    session: Annotated[AsyncSession, Depends(get_session)] = None,
):
    sess = await _get_owned_session(session, sid, current_user)
    if sess.status != "active":
        raise HTTPException(409, detail={"code": "SESSION_NOT_ACTIVE", "status": sess.status})

    text = (payload.text or "").strip()
    if not text:
        raise HTTPException(422, detail="text is required.")
    text = text[:2000]
    input_mode = payload.input_mode if payload.input_mode in ("typed", "voice") else None

    now = datetime.utcnow()
    # Already at the cap → no more turns; tell the UI to end & score.
    if sess.rep_turns >= P.MAX_REP_TURNS or _elapsed_minutes(sess, now) >= P.MAX_SESSION_MINUTES:
        return {"done": True, "rep_turns": sess.rep_turns, "limits": _limits()}

    prior = await _turns(session, sid)
    prior_dicts = [{"role": t.role, "text": t.text} for t in prior]
    next_idx = (prior[-1].idx if prior else -1) + 1

    system = await _rebuild_system(session, sess)

    # First rep message → the session now counts (misclicks don't).
    first_message = not sess.counted

    # Store the rep turn, generate the customer reply, commit atomically — if Claude
    # fails we roll back so the rep can retry and nothing is half-written/counted.
    session.add(PracticeTurn(
        session_id=sid, idx=next_idx, role="rep", text=text, input_mode=input_mode, created_at=now,
    ))
    try:
        reply, cost = await P.generate_reply(system, prior_dicts, text, current_user.id)
    except P.PracticeUnavailable:
        await session.rollback()
        raise HTTPException(502, detail={"code": "PRACTICE_UNAVAILABLE"})

    reply_idx = next_idx + 1
    session.add(PracticeTurn(
        session_id=sid, idx=reply_idx, role="customer", text=reply, input_mode=None, created_at=datetime.utcnow(),
    ))

    sess.rep_turns += 1
    sess.cost_usd = (sess.cost_usd or P.to_decimal(0)) + P.to_decimal(cost)
    if first_message:
        sess.counted = True
        sess.first_message_at = now
    session.add(sess)
    await session.commit()
    await session.refresh(sess)

    if first_message:
        await log_activity(
            current_user, "practice_counted", inventory_id=sess.inventory_id, ref_id=sess.id,
            meta={"scenario": sess.scenario, "difficulty": sess.difficulty},
        )

    done = sess.rep_turns >= P.MAX_REP_TURNS or _elapsed_minutes(sess, datetime.utcnow()) >= P.MAX_SESSION_MINUTES
    return {
        "reply": {"text": reply, "idx": reply_idx},
        "rep_turns": sess.rep_turns,
        "done": done,
        "limits": _limits(),
    }


# ── POST /sessions/{id}/tts ────────────────────────────────────
@router.post("/sessions/{sid}/tts")
async def turn_tts(
    sid: int,
    payload: TtsIn,
    current_user=Depends(require_dealership_member),
    session: Annotated[AsyncSession, Depends(get_session)] = None,
):
    sess = await _get_owned_session(session, sid, current_user)
    turn = (await session.exec(
        select(PracticeTurn).where(
            PracticeTurn.session_id == sid, PracticeTurn.idx == payload.turn_idx
        )
    )).first()
    if not turn:
        raise HTTPException(404, detail="Turn not found.")
    if turn.role != "customer":
        raise HTTPException(400, detail="Only customer turns have audio.")
    if not (turn.text or "").strip():
        raise HTTPException(400, detail="Turn has no text.")

    key = f"practice/{sid}/turn_{payload.turn_idx}.mp3"

    # Cache: if the audio already exists, re-sign it and skip ElevenLabs.
    exists = await asyncio.to_thread(s3.key_exists, key)  # bug #49 (sync boto3)
    if exists:
        url = await asyncio.to_thread(s3.create_presigned_download_url, key, 3600)
        return {"url": url, "cached": True}

    voice_id = P.pick_voice(sess.language, sess.id)
    try:
        audio = await text_to_speech(
            turn.text, voice_id, model_id="eleven_turbo_v2",
            user_id=current_user.id, call_type="practice_tts",
        )
    except Exception:  # noqa: BLE001
        raise HTTPException(502, detail={"code": "TTS_UNAVAILABLE"})

    await asyncio.to_thread(s3.upload_bytes, audio, key, "audio/mpeg")
    url = await asyncio.to_thread(s3.create_presigned_download_url, key, 3600)

    sess.voice_chars = (sess.voice_chars or 0) + len(turn.text)
    sess.cost_usd = (sess.cost_usd or P.to_decimal(0)) + P.to_decimal(len(turn.text) * P.TTS_USD_PER_CHAR)
    session.add(sess)
    await session.commit()

    return {"url": url, "cached": False}


# ── POST /sessions/{id}/end ────────────────────────────────────
@router.post("/sessions/{sid}/end")
async def end_session(
    sid: int,
    current_user=Depends(require_dealership_member),
    session: Annotated[AsyncSession, Depends(get_session)] = None,
):
    sess = await _get_owned_session(session, sid, current_user)

    # Idempotent — already scored.
    if sess.status == "completed":
        return {"status": "completed", **_scores_payload(sess)}

    turns = await _turns(session, sid)
    rep_turns = [t for t in turns if t.role == "rep"]
    if not rep_turns:
        # Never engaged — nothing to score.
        sess.status = "abandoned"
        sess.ended_at = datetime.utcnow()
        session.add(sess)
        await session.commit()
        return {"status": "abandoned", "scores": None, "overall": None, "tips": [], "summary": None}

    transcript = [{"role": t.role, "text": t.text} for t in turns]
    car_context = await _car_context_for(session, sess)

    try:
        parsed, cost = await P.score_session(
            sess.scenario, sess.difficulty, sess.language, car_context, transcript, current_user.id
        )
    except P.PracticeUnavailable:
        raise HTTPException(502, detail={"code": "SCORING_UNAVAILABLE"})

    scores_obj = {**parsed["scores"], "overall": parsed["overall"]}
    sess.scores_json = json.dumps(scores_obj)
    sess.summary = parsed["summary"]
    sess.tips_json = json.dumps(parsed["tips"])
    sess.cost_usd = (sess.cost_usd or P.to_decimal(0)) + P.to_decimal(cost)
    sess.status = "completed"
    sess.ended_at = datetime.utcnow()
    session.add(sess)
    await session.commit()
    await session.refresh(sess)

    await log_activity(
        current_user, "practice_completed", inventory_id=sess.inventory_id, ref_id=sess.id,
        meta={"scenario": sess.scenario, "overall": parsed["overall"], "rep_turns": sess.rep_turns},
    )

    return {"status": "completed", **_scores_payload(sess)}


# ── GET /sessions (history) ────────────────────────────────────
@router.get("/sessions")
async def list_sessions(
    current_user=Depends(require_dealership_member),
    session: Annotated[AsyncSession, Depends(get_session)] = None,
    limit: int = Query(default=20),
):
    limit = min(max(limit, 1), 100)
    rows = (await session.exec(
        select(PracticeSession)
        .where(PracticeSession.user_id == current_user.id)
        .order_by(PracticeSession.started_at.desc())
        .limit(limit)
    )).all()

    # Car titles in one query.
    inv_ids = {r.inventory_id for r in rows if r.inventory_id}
    titles: dict = {}
    if inv_ids:
        cars = (await session.exec(
            select(DealershipInventory).where(DealershipInventory.id.in_(inv_ids))
        )).all()
        titles = {c.id: P.build_car_context(c)[0].splitlines()[0].replace("VEHICLE: ", "") for c in cars}

    out = []
    for r in rows:
        scores = json.loads(r.scores_json) if r.scores_json else None
        overall = scores.get("overall") if isinstance(scores, dict) else None
        out.append({
            "id": r.id,
            "scenario": r.scenario,
            "scenario_label": P.scenario_label(r.scenario),
            "difficulty": r.difficulty,
            "language": r.language,
            "status": r.status,
            "counted": r.counted,
            "overall": overall,
            "summary": r.summary,
            "car": {"id": r.inventory_id, "title": titles.get(r.inventory_id)} if r.inventory_id else None,
            "started_at": r.started_at,
            "ended_at": r.ended_at,
        })
    return {"items": out}


# ── GET /sessions/{id} (one, owner only) ───────────────────────
@router.get("/sessions/{sid}")
async def get_session_detail(
    sid: int,
    current_user=Depends(require_dealership_member),
    session: Annotated[AsyncSession, Depends(get_session)] = None,
):
    sess = await _get_owned_session(session, sid, current_user)
    turns = await _turns(session, sid)
    # A completed session with no turns means the transcript was purged (30d).
    purged = sess.status in ("completed", "abandoned") and not turns
    transcript = [
        {"idx": t.idx, "role": t.role, "text": t.text, "input_mode": t.input_mode}
        for t in turns
    ]
    row = await _load_car(session, sess.inventory_id, sess.dealership_id)
    car_title = P.build_car_context(row)[0].splitlines()[0].replace("VEHICLE: ", "") if row else None

    return {
        "id": sess.id,
        "scenario": sess.scenario,
        "scenario_label": P.scenario_label(sess.scenario),
        "difficulty": sess.difficulty,
        "language": sess.language,
        "status": sess.status,
        "counted": sess.counted,
        "rep_turns": sess.rep_turns,
        "car": {"id": sess.inventory_id, "title": car_title} if sess.inventory_id else None,
        "started_at": sess.started_at,
        "first_message_at": sess.first_message_at,
        "ended_at": sess.ended_at,
        "transcript": transcript,
        "transcript_purged": purged,
        **_scores_payload(sess),
        "limits": _limits(),
    }
