from __future__ import annotations

"""
Sales-practice engine (step 4).

A rep role-plays a scenario against an AI customer (Claude Haiku) using a REAL
inventory car, then gets scored by Claude Sonnet against a 5-skill rubric.

This module owns the prompts, the grounding (car data), and the Claude calls.
The routes (app/api/routes/practice.py) own the DB, caps, and the HTTP shape.

GROUNDING — the same anti-fabrication discipline as app/services/highlights.py:
  the AI customer and the product-knowledge quiz may only reference facts about
  the chosen car that appear in CAR DATA (the inventory row + NHTSA decode +
  captured detail-page specs/highlights/packages). We reuse the highlights
  helpers verbatim so the fact block is byte-for-byte the same the rep sees in
  Lookup. The quiz is GRADED against that same data.

Caps live in the route (10 rep turns / 8 minutes); the constants are here so both
sides agree.
"""

import json
import re
from decimal import Decimal
from typing import List, Optional, Tuple

import anthropic

from app.core.config import get_settings
from app.services import highlights as H

settings = get_settings()

# Bump to force a behavior change to be visible (stored on nothing today, but a
# single knob the whole file reads; include it in logs if we ever A/B prompts).
PRACTICE_PROMPT_VERSION = "1"

CUSTOMER_MODEL = "claude-haiku-4-5-20251001"   # the AI customer (cheap, fast)
SCORE_MODEL = "claude-sonnet-4-6"              # scoring (project-wide Sonnet, bug #3)

# Session caps (the route enforces; exposed so POST returns them to the UI).
MAX_REP_TURNS = 10
MAX_SESSION_MINUTES = 8

# Cost estimate rates (USD). Dashboard Analytics.jsx carries the display rates;
# these feed practice_sessions.cost_usd so a manager report has a per-session cost.
_HAIKU_IN = 1.0 / 1_000_000     # $1 / 1M input tokens
_HAIKU_OUT = 5.0 / 1_000_000    # $5 / 1M output tokens
_SONNET_IN = 3.0 / 1_000_000    # $3 / 1M input tokens
_SONNET_OUT = 15.0 / 1_000_000  # $15 / 1M output tokens
# ElevenLabs bills per character; ~$0.24/1k chars on our tier (estimate).
TTS_USD_PER_CHAR = 0.00024

_client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)

VALID_SCENARIOS = {
    "monthly_payment",
    "trade_in",
    "think_about_it",
    "competitor_price",
    "product_quiz",
    "appointment",
}
VALID_DIFFICULTIES = {"easy", "medium", "hard"}

# The hidden first user turn so the messages array starts with `user` even though
# the CUSTOMER speaks first (Anthropic requires the first message to be user).
# Never stored, never shown.
_KICKOFF = (
    "You are the customer. Begin the conversation now — say your very first line "
    "to the salesperson, in character. Keep it to one or two sentences."
)


# ── Persona voices (from the S1 diagnosis shortlist) ──────────────────────────
_VOICES = {
    ("en", "male"): "Gubgw9l4dtIoQA9YZHgx",    # Brian
    ("en", "female"): "llNlEi50DSCIEuoOIaH7",
    ("es", "male"): "zDMHo7CPscBTgfDtPOWl",     # Claus
    ("es", "female"): "G4IAP30yc6c1gK0csDfu",
}


def pick_voice(language: str, session_id: int) -> str:
    """Deterministic persona voice: alternate male/female by session id, per language."""
    lang = "es" if language == "es" else "en"
    gender = "female" if (session_id % 2 == 1) else "male"
    return _VOICES[(lang, gender)]


# ── Scenario definitions ──────────────────────────────────────────────────────
# Each scenario gives the customer a goal/objection. The quiz scenario flips it —
# the customer probes the rep's product knowledge. Difficulty tunes persistence.
_SCENARIOS = {
    "monthly_payment": {
        "label": "Monthly-payment buyer",
        "goal": (
            "You care almost entirely about the MONTHLY PAYMENT, not the total "
            "price. You keep steering back to 'what's my payment going to be?' and "
            "you have a number in your head that feels tight. You get uneasy when "
            "the salesperson talks price/term/rate instead of the monthly number."
        ),
    },
    "trade_in": {
        "label": "Trade-in value disagreement",
        "goal": (
            "You have a trade-in and you believe it's worth noticeably more than "
            "the dealership is offering (you saw higher numbers online). You push "
            "back on the appraisal and feel a little insulted by a low offer."
        ),
    },
    "think_about_it": {
        "label": "Needs to think about it / talk to a spouse",
        "goal": (
            "You like the car but you're not ready to commit today — you 'need to "
            "think about it' and 'talk to your spouse' before deciding. You deflect "
            "closing attempts politely but firmly."
        ),
    },
    "competitor_price": {
        "label": "Dealer down the road quoted less",
        "goal": (
            "You claim a competing dealership down the road quoted you a lower "
            "price on a similar vehicle, and you expect this dealership to match or "
            "beat it. You're skeptical of reasons the price here is fair."
        ),
    },
    "product_quiz": {
        "label": "Product-knowledge quiz",
        "goal": (
            "You are a detail-oriented buyer who asks specific QUESTIONS about THIS "
            "car — its features, equipment, drivetrain, trim, mileage, condition, "
            "and what's included — to see if the salesperson really knows the "
            "vehicle. Ask one focused question at a time. Only ask about things "
            "that could plausibly relate to the CAR DATA; do not invent exotic "
            "features. If the salesperson bluffs or gets something wrong, press "
            "gently for specifics."
        ),
    },
    "appointment": {
        "label": "Scheduled appointment",
        "goal": (
            "You are the customer who booked this appointment. Behave according to "
            "the APPOINTMENT CONTEXT below (your situation, budget, who's with you, "
            "and concerns). Raise your real concerns naturally as the conversation "
            "goes."
        ),
    },
}

_DIFFICULTY_RULES = {
    "easy": (
        "DIFFICULTY: EASY. You are friendly and fairly easy to work with. You "
        "raise your concern once, and if the salesperson gives a reasonable, "
        "respectful answer you warm up and move toward agreeing."
    ),
    "medium": (
        "DIFFICULTY: MEDIUM. You are a normal, slightly guarded customer. You push "
        "back a couple of times and need the salesperson to actually address your "
        "concern before you soften."
    ),
    "hard": (
        "DIFFICULTY: HARD. You are skeptical and persistent. You hold your ground, "
        "re-raise your objection in new ways, and only give ground to genuinely "
        "strong, specific handling. You never fold just because you're asked to."
    ),
}


def scenario_label(scenario: str) -> str:
    s = _SCENARIOS.get(scenario)
    return s["label"] if s else scenario


# ── Grounding: car data block (reuse highlights helpers verbatim) ─────────────
def build_car_context(row) -> Tuple[str, str]:
    """Return (car_data_text, data_quality) for the chosen inventory car.

    Reuses app/services/highlights helpers so the facts are IDENTICAL to what the
    rep sees in Lookup — same anti-fabrication surface.
    """
    if row is None:
        return ("(no specific vehicle selected)", "basic")
    vehicle = H._vehicle_line(row)
    facts = H._facts_block(row)
    specs = H._specs_block(row)
    dq = H.data_quality(row)
    parts = [f"VEHICLE: {vehicle}", "", "KNOWN FACTS (inventory + NHTSA decode):", facts]
    if specs:
        parts += ["", "CONFIRMED DETAIL-PAGE DATA:", specs]
    else:
        parts += ["", "CONFIRMED DETAIL-PAGE DATA: (none captured)"]
    return ("\n".join(parts), dq)


def _lang_rule(language: str) -> str:
    if language == "es":
        return (
            "LANGUAGE: Respond ENTIRELY in natural, conversational Latin-American "
            "Spanish exactly as a customer on a dealership floor would speak — not "
            "a textbook translation."
        )
    return "LANGUAGE: Respond entirely in natural, conversational English."


# ── Customer system prompt ────────────────────────────────────────────────────
def build_customer_system(
    scenario: str,
    difficulty: str,
    language: str,
    car_context: str,
    data_quality: str,
    appointment_context: Optional[str] = None,
) -> str:
    sc = _SCENARIOS.get(scenario, _SCENARIOS["monthly_payment"])
    diff = _DIFFICULTY_RULES.get(difficulty, _DIFFICULTY_RULES["medium"])

    basic_note = ""
    if data_quality == "basic":
        basic_note = (
            "\nNOTE: Only model-level facts are known for this car (no detailed "
            "spec sheet). Don't ask about or claim specific optional equipment as "
            "if it's confirmed — ask open questions instead."
        )

    appt = ""
    if scenario == "appointment" and appointment_context:
        appt = f"\n\nAPPOINTMENT CONTEXT (this is your real situation):\n{appointment_context}"

    return f"""You are role-playing as a realistic car-dealership CUSTOMER so a salesperson can practice their skills. You are NOT an assistant and NOT a coach.

ABSOLUTE RULES — never break these:
- Stay 100% in character as the customer at all times.
- NEVER reveal or hint that you are an AI, a simulation, a bot, or a coach. NEVER give the salesperson tips, feedback, scores, or meta-commentary. If asked whether you're an AI, react like a slightly puzzled real person and move on.
- Keep EVERY reply SHORT — at most 2 sentences, like real spoken dialogue.
- You are considering THIS specific vehicle. Only reference facts about the car that appear in the CAR DATA below. NEVER invent features, numbers, packages, trims, or history that are not in that data. If you're curious about something not in the data, ASK about it ("does it have...?") rather than stating it as fact.
- React naturally to what the salesperson actually says. Don't monologue. Don't read a script.

YOUR ROLE THIS SESSION — {sc['label']}:
{sc['goal']}

{diff}

{_lang_rule(language)}{basic_note}

CAR DATA (the only facts you may rely on about the vehicle):
{car_context}{appt}"""


# ── Claude helpers ────────────────────────────────────────────────────────────
def _usage_cost(message, in_rate: float, out_rate: float) -> float:
    u = getattr(message, "usage", None)
    i = getattr(u, "input_tokens", 0) or 0
    o = getattr(u, "output_tokens", 0) or 0
    return i * in_rate + o * out_rate


async def _log_usage(call_type: str, message, model: str, user_id: Optional[int]) -> None:
    try:
        from app.services.analytics import record_api_usage
        u = getattr(message, "usage", None)
        await record_api_usage(
            call_type,
            user_id=user_id,
            quantity=1,
            input_tokens=getattr(u, "input_tokens", None),
            output_tokens=getattr(u, "output_tokens", None),
            model=model,
        )
    except Exception as e:  # noqa: BLE001
        print(f"[usage] {call_type} log failed: {e}")


def _clean_reply(text: str) -> str:
    """Collapse whitespace and keep the reply to ~2 sentences / short length."""
    if not text:
        return ""
    t = " ".join(text.strip().split())
    # Hard cap so a runaway Haiku turn can't blow up the UI.
    return t[:600]


class PracticeUnavailable(Exception):
    """Claude failed or returned nothing usable. Route → 502."""


async def generate_opening(
    system: str, user_id: Optional[int]
) -> Tuple[str, float]:
    """The customer's first line (turn 0)."""
    try:
        message = await _client.messages.create(
            model=CUSTOMER_MODEL,
            max_tokens=120,
            system=system,
            messages=[{"role": "user", "content": _KICKOFF}],
            timeout=45.0,
        )
    except anthropic.APIError as e:
        raise PracticeUnavailable(str(e)) from e
    await _log_usage("practice_customer", message, CUSTOMER_MODEL, user_id)
    text = _clean_reply(message.content[0].text if message.content else "")
    if not text:
        raise PracticeUnavailable("empty opening")
    return text, _usage_cost(message, _HAIKU_IN, _HAIKU_OUT)


async def generate_reply(
    system: str,
    prior_turns: List[dict],  # [{role: 'rep'|'customer', text}] in idx order, incl. turn 0
    rep_text: str,
    user_id: Optional[int],
) -> Tuple[str, float]:
    """Customer's reply to the rep's latest message."""
    messages = [{"role": "user", "content": _KICKOFF}]
    for t in prior_turns:
        role = "assistant" if t["role"] == "customer" else "user"
        messages.append({"role": role, "content": t["text"] or ""})
    messages.append({"role": "user", "content": rep_text})
    try:
        message = await _client.messages.create(
            model=CUSTOMER_MODEL,
            max_tokens=160,
            system=system,
            messages=messages,
            timeout=45.0,
        )
    except anthropic.APIError as e:
        raise PracticeUnavailable(str(e)) from e
    await _log_usage("practice_customer", message, CUSTOMER_MODEL, user_id)
    text = _clean_reply(message.content[0].text if message.content else "")
    if not text:
        raise PracticeUnavailable("empty reply")
    return text, _usage_cost(message, _HAIKU_IN, _HAIKU_OUT)


# ── Scoring ───────────────────────────────────────────────────────────────────
_SKILLS = [
    "rapport_discovery",
    "product_knowledge_value",
    "objection_handling",
    "payment_conversation",
    "closing_next_step",
]

_SCORE_SYSTEM = (
    "You are an experienced automotive sales manager reviewing a practice role-play "
    "between one of your salespeople and a customer. Score fairly and specifically. "
    "Your output is read by the salesperson AND by their manager, so the summary "
    "must be professional and must NOT quote the transcript verbatim."
)


def _transcript_text(turns: List[dict]) -> str:
    lines = []
    for t in turns:
        who = "Customer" if t["role"] == "customer" else "Salesperson"
        lines.append(f"{who}: {t['text'] or ''}")
    return "\n".join(lines)


def build_score_user_prompt(
    scenario: str, difficulty: str, language: str, car_context: str, turns: List[dict]
) -> str:
    transcript = _transcript_text(turns)
    lang_note = (
        "The conversation is in Spanish; write the summary and tips in Spanish."
        if language == "es"
        else "Write the summary and tips in English."
    )
    return f"""Scenario: {scenario_label(scenario)} (difficulty: {difficulty}).

CAR DATA the salesperson was supposed to know (grade product knowledge ONLY against this; if the salesperson stated a vehicle fact that is NOT supported here, treat it as a mistake / possible fabrication, not knowledge):
{car_context}

TRANSCRIPT:
{transcript}

Score the SALESPERSON on each of these five skills from 1 to 10. If a skill genuinely did not come up in this conversation, return null for it (do NOT guess a number):
- rapport_discovery: building rapport and discovering the customer's needs
- product_knowledge_value: product knowledge and building value in the vehicle
- objection_handling: handling the customer's objections
- payment_conversation: controlling / guiding the payment or price conversation
- closing_next_step: closing or securing a clear next step

Then give:
- overall: a single 1-10 overall score
- tips: exactly TWO short, concrete coaching tips for this salesperson
- summary: 2-3 sentences, manager-safe, describing how the session went. {lang_note} Do NOT include any direct quotes from the transcript.

Return ONLY this JSON object, no markdown, no commentary:
{{
  "scores": {{"rapport_discovery": <1-10 or null>, "product_knowledge_value": <1-10 or null>, "objection_handling": <1-10 or null>, "payment_conversation": <1-10 or null>, "closing_next_step": <1-10 or null>}},
  "overall": <1-10>,
  "tips": ["tip one", "tip two"],
  "summary": "2-3 sentence manager-safe summary with no quotes"
}}"""


def _clip_score(v):
    if v is None:
        return None
    try:
        n = int(round(float(v)))
    except (ValueError, TypeError):
        return None
    return max(1, min(10, n))


def _parse_score(raw: str) -> Optional[dict]:
    if not raw:
        return None
    text = raw.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(obj, dict):
        return None
    raw_scores = obj.get("scores") or {}
    scores = {k: _clip_score(raw_scores.get(k)) for k in _SKILLS}
    overall = _clip_score(obj.get("overall"))
    if overall is None:
        # Fall back to the mean of the present skills so we always store a number.
        present = [v for v in scores.values() if v is not None]
        overall = int(round(sum(present) / len(present))) if present else None
    tips = obj.get("tips")
    if not isinstance(tips, list):
        tips = []
    tips = [str(t).strip() for t in tips if str(t).strip()][:2]
    summary = str(obj.get("summary") or "").strip()[:1000]
    return {"scores": scores, "overall": overall, "tips": tips, "summary": summary}


async def score_session(
    scenario: str,
    difficulty: str,
    language: str,
    car_context: str,
    turns: List[dict],
    user_id: Optional[int],
) -> Tuple[dict, float]:
    """Run Sonnet scoring. Raises PracticeUnavailable on API error / unparseable."""
    user_prompt = build_score_user_prompt(scenario, difficulty, language, car_context, turns)
    try:
        message = await _client.messages.create(
            model=SCORE_MODEL,
            max_tokens=700,
            system=_SCORE_SYSTEM,
            messages=[{"role": "user", "content": user_prompt}],
            timeout=60.0,
        )
        await _log_usage("practice_score", message, SCORE_MODEL, user_id)
        parsed = _parse_score(message.content[0].text if message.content else "")
        if parsed is None:
            retry = await _client.messages.create(
                model=SCORE_MODEL,
                max_tokens=700,
                system=_SCORE_SYSTEM,
                messages=[{"role": "user", "content": user_prompt + "\n\nIMPORTANT: return ONLY the JSON object."}],
                timeout=60.0,
            )
            await _log_usage("practice_score", retry, SCORE_MODEL, user_id)
            message = retry  # cost of the attempt that counts
            parsed = _parse_score(retry.content[0].text if retry.content else "")
    except anthropic.APIError as e:
        raise PracticeUnavailable(str(e)) from e
    if parsed is None:
        raise PracticeUnavailable("unparseable score")
    return parsed, _usage_cost(message, _SONNET_IN, _SONNET_OUT)


def to_decimal(cost: float) -> Decimal:
    return Decimal(str(round(cost, 4)))
