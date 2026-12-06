from __future__ import annotations

"""
Appointment prep (step 4) — a one-screen briefing for a rep before a customer
appointment. Base Dealership-plan feature (no add-on needed).

Input: a customer first name, 1-3 inventory cars, free-text notes (trade-in,
budget, who's coming, concerns). Output: talking points per car, likely
objections + responses, 3-5 discovery questions, plus alternatives.

GROUNDING / REUSE:
  - Talking points REUSE the cached highlights for each car — we never regenerate
    highlights here (if a car has none cached, we tell Claude to work from the
    car facts conservatively, same anti-fabrication rule as highlights.py).
  - Alternatives come from the existing alternatives search (computed in code via
    app/services/alternatives.py), NOT from Claude.

Claude Sonnet writes the objections, responses, discovery questions, and tailors
talking points to the customer's notes. Cost ~ $0.02; logged as `appointment_prep`.
"""

import json
import re
from decimal import Decimal
from typing import List, Optional, Tuple

import anthropic
from sqlmodel import select

from app.core.config import get_settings
from app.models.inventory_highlights import InventoryHighlights
from app.services import highlights as H
from app.services.alternatives import find_alternatives

settings = get_settings()

MODEL = "claude-sonnet-4-6"
_client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)

_SONNET_IN = 3.0 / 1_000_000
_SONNET_OUT = 15.0 / 1_000_000


class PrepUnavailable(Exception):
    """Claude failed / returned nothing usable. Route → 502."""


async def _cached_highlights_for(session, row, language: str) -> Optional[list]:
    """Read cached highlights for a car (preferred language, else any). Never generates."""
    pref = (await session.exec(
        select(InventoryHighlights).where(
            InventoryHighlights.inventory_id == row.id,
            InventoryHighlights.language == language,
        )
    )).first()
    chosen = pref
    if chosen is None:
        chosen = (await session.exec(
            select(InventoryHighlights).where(
                InventoryHighlights.inventory_id == row.id,
            )
        )).first()
    if chosen is None or not chosen.highlights_json:
        return None
    try:
        data = json.loads(chosen.highlights_json)
        return data if isinstance(data, list) else None
    except (ValueError, TypeError):
        return None


def _car_block(row, cached: Optional[list]) -> str:
    vehicle = H._vehicle_line(row)
    facts = H._facts_block(row)
    lines = [f"CAR (inventory_id={row.id}): {vehicle}", facts]
    if cached:
        hl = "\n".join(
            f"  - {h.get('title', '')}: {h.get('detail', '')}" for h in cached if isinstance(h, dict)
        )
        lines.append("Cached talking points (reuse these as the basis):\n" + hl)
    else:
        lines.append("Cached talking points: (none — be conservative, use only the facts above)")
    return "\n".join(lines)


def _lang_note(language: str) -> str:
    return (
        "Write the entire briefing in natural, conversational Latin-American Spanish."
        if language == "es"
        else "Write the entire briefing in natural, conversational English."
    )


def build_prompt(customer_name: str, notes: str, car_blocks: List[str], language: str) -> Tuple[str, str]:
    system = (
        "You are an automotive sales manager preparing one of your salespeople for "
        "an upcoming customer appointment. You are precise and never invent vehicle "
        "features that aren't in the provided data — a salesperson repeating a false "
        "claim loses trust and creates legal risk."
    )
    cars = "\n\n".join(car_blocks)
    user = f"""Prepare a concise, one-screen appointment briefing.

CUSTOMER FIRST NAME: {customer_name or "(not given)"}

SALESPERSON'S NOTES (trade-in, budget, who's coming, concerns):
{notes or "(none provided)"}

CARS OF INTEREST:
{cars}

{_lang_note(language)}

RULES:
- Talking points per car must be based on that car's cached talking points and facts above. NEVER claim a feature/package/number that isn't in the provided data.
- Likely objections must be grounded in the customer's notes and these cars (e.g. trade-in value, monthly payment, price vs. a competitor, timing).
- Discovery questions should help the salesperson uncover needs and move toward a sale.

Return ONLY this JSON object, no markdown, no commentary:
{{
  "per_car": [
    {{"inventory_id": <int>, "talking_points": [{{"title": "short", "detail": "1-2 sentences"}}]}}
  ],
  "objections": [
    {{"objection": "what the customer may say", "response": "how to respond"}}
  ],
  "discovery_questions": ["question 1", "question 2", "question 3"]
}}"""
    return system, user


def _parse(raw: str) -> Optional[dict]:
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
    per_car = obj.get("per_car") if isinstance(obj.get("per_car"), list) else []
    clean_per_car = []
    for c in per_car:
        if not isinstance(c, dict):
            continue
        tps = []
        for tp in (c.get("talking_points") or []):
            if isinstance(tp, dict):
                title = str(tp.get("title", "")).strip()[:120]
                detail = str(tp.get("detail", "")).strip()[:400]
                if title or detail:
                    tps.append({"title": title, "detail": detail})
        clean_per_car.append({"inventory_id": c.get("inventory_id"), "talking_points": tps[:6]})
    objections = []
    for o in (obj.get("objections") or []):
        if isinstance(o, dict):
            obj_text = str(o.get("objection", "")).strip()[:300]
            resp = str(o.get("response", "")).strip()[:600]
            if obj_text or resp:
                objections.append({"objection": obj_text, "response": resp})
    questions = [
        str(q).strip()[:300]
        for q in (obj.get("discovery_questions") or []) if str(q).strip()
    ][:6]
    return {
        "per_car": clean_per_car,
        "objections": objections[:8],
        "discovery_questions": questions,
    }


async def generate_briefing(
    session, customer_name: str, notes: str, rows: list, language: str, user_id: Optional[int]
) -> Tuple[dict, Decimal]:
    """Build the full briefing dict + return (briefing, cost_usd).

    rows: the loaded DealershipInventory rows (already scoped to the dealership).
    """
    car_blocks = []
    for row in rows:
        cached = await _cached_highlights_for(session, row, language)
        car_blocks.append(_car_block(row, cached))

    system, user = build_prompt(customer_name, notes, car_blocks, language)
    try:
        message = await _client.messages.create(
            model=MODEL, max_tokens=1400, system=system,
            messages=[{"role": "user", "content": user}], timeout=60.0,
        )
    except anthropic.APIError as e:
        raise PrepUnavailable(str(e)) from e

    try:
        from app.services.analytics import record_api_usage
        u = getattr(message, "usage", None)
        await record_api_usage(
            "appointment_prep", user_id=user_id, quantity=1,
            input_tokens=getattr(u, "input_tokens", None),
            output_tokens=getattr(u, "output_tokens", None), model=MODEL,
        )
    except Exception as e:  # noqa: BLE001
        print(f"[usage] appointment_prep log failed: {e}")

    parsed = _parse(message.content[0].text if message.content else "")
    if parsed is None:
        raise PrepUnavailable("unparseable briefing")

    # Alternatives from the existing search — code, not Claude. Dedup across cars,
    # excluding the cars already in the briefing.
    chosen_ids = {r.id for r in rows}
    seen = set(chosen_ids)
    alternatives = []
    for row in rows:
        for alt in await find_alternatives(session, row, limit=5):
            aid = alt.get("id")
            if aid in seen:
                continue
            seen.add(aid)
            # Slim to JSON-safe primitives (the full Read dict carries datetimes).
            alternatives.append({
                "inventory_id": aid,
                "title": " ".join(str(p) for p in [alt.get("year"), alt.get("make"), alt.get("model"), alt.get("trim")] if p),
                "price": alt.get("price"),
                "mileage": alt.get("mileage"),
                "price_diff": alt.get("price_diff"),
                "listing_url": alt.get("listing_url"),
            })
    parsed["alternatives"] = alternatives[:5]

    # Attach a title to each per_car entry for display.
    title_by_id = {r.id: H._vehicle_line(r) for r in rows}
    for c in parsed["per_car"]:
        c["title"] = title_by_id.get(c.get("inventory_id"), "")

    u = getattr(message, "usage", None)
    cost = (getattr(u, "input_tokens", 0) or 0) * _SONNET_IN + (getattr(u, "output_tokens", 0) or 0) * _SONNET_OUT
    return parsed, Decimal(str(round(cost, 4)))


def appointment_context_from_prep(prep, rows: list) -> str:
    """Build the customer persona context for scenario 'appointment' from a prep row."""
    lines = [f"Customer first name: {prep.customer_name or '(unknown)'}"]
    if prep.notes:
        lines.append(f"Situation / notes: {prep.notes}")
    if rows:
        cars = ", ".join(H._vehicle_line(r) for r in rows)
        lines.append(f"Cars you came to look at: {cars}")
    return "\n".join(lines)
