"""Approval, the gate, the one call and its result (Booking package; docs/design.md §6.4–6.9, §7).

Safety rests on conditional UPDATEs: approval (proposed -> approved), the claim (approved -> calling) and the
result (calling -> final) each succeed at most once, so double taps, retries and racing workers cannot
dial twice or report twice. The number dialled always comes from the places row (or CALL_TEST_NUMBER
outside prod).
"""

import json
import logging
import re
import secrets
import unicodedata
from datetime import date, datetime, timedelta
from datetime import time as dtime
from typing import Any

import httpx
from sqlalchemy import func, select, update

from app import agent, db, i18n, places, plan, sarvam, telegram, worker
from app.config import get_settings
from app.db import Booking, Event, Place, PlanItem, PlannerSession, UsageDaily, User
from app.ist import IST, now_ist, now_utc, today_ist

log = logging.getLogger("bookings")

PROPOSAL_TTL = timedelta(minutes=30)
MIN_LEAD = timedelta(minutes=30)  # booking time must be at least this far ahead (propose and gate)
MAX_FALLBACK_GAP = timedelta(minutes=90)
PLACE_MAX_AGE = timedelta(hours=1)
CALL_HOURS = (dtime(9, 0), dtime(21, 30))  # IST window in which we phone anyone
DIAL_TIMEOUT = 20.0
FIRST_CHECK = timedelta(minutes=10)
CHECK_EVERY = timedelta(minutes=5)
RESULT_DEADLINE = timedelta(minutes=30)
STUCK_AFTER = timedelta(minutes=2)
SURE = 0.9  # Prism probability needed to approve by text or to confirm a call
VOICE_BASE = "https://apps.sarvam.ai/api"
BAD_ENDINGS = ("declined", "unclear", "not_reached", "not_called")
NOT_CONNECTED = ("no_answer", "busy", "failed")
E164 = re.compile(r"^\+[1-9]\d{7,14}$")
INDIA = "+91"  # we only ever ring Indian numbers (cost, and the connection is an Indian one)

_HELLO = "Hello, I'm an AI assistant calling on behalf of a customer, {customer_first_name}. "
GREETINGS = {  # by call_purpose (and "callback"); fixed text so the AI disclosure always comes first
    "book": _HELLO + "I'd like to book {service} for {booking_date} at {booking_time}. Is that possible?",
    "callback": "Hello, I'm an AI assistant calling back on behalf of {customer_first_name} about {service}. "
    "You'd offered {booking_time} on {booking_date}, and the customer would like that. Could you book it?",
    "cancel": _HELLO + "I'd like to cancel a booking for {service} on {booking_date} at {booking_time}. "
    "Could you help with that?",
    "reschedule": _HELLO + "I'd like to move a booking for {service} from {original_date} at {original_time} "
    "to {booking_date} at {booking_time}. Is that possible?",
    "inquire": _HELLO + "I have a quick question: {question}",
}

# English reasons for the planner after a failed booking (alt: button); not shown to the user directly.
_WHY = {
    "declined": "they had no table",
    "not_reached": "nobody answered the phone",
    "unclear": "the call did not clearly confirm a table",
    "not_called": "I could not place the call",
}


def _client() -> httpx.AsyncClient:
    """One client per request; tests replace this with an httpx.MockTransport client."""
    return httpx.AsyncClient(timeout=DIAL_TIMEOUT)


# --- small helpers -------------------------------------------------------------------------------


async def _t(user: User, key: str, **values: object) -> str:
    return await i18n.t(key, user.lang, user.script, **values)


def _service(b: Booking) -> str:
    """What the call is about, as the phone agent says it; a booking without a service is a table."""
    return b.service or ("" if b.kind == "inquire" else f"a table for {b.party_size} people")


def _k(b: Booking, key: str) -> str:
    """The generic wording of a template for a booking that isn't a table (the table text stays as it was)."""
    return f"{key}_any" if b.service and f"{key}_any" in i18n.TEMPLATES else key


def _alt_button(text: str, booking_id: int) -> telegram.Buttons:
    return [[(text, f"alt:{booking_id}")]]


def _booking_dt(b: Booking) -> datetime:
    return datetime.combine(b.local_date, b.time, IST)


def _spoken(t: dtime) -> str:
    """17:00 -> "5 PM", 17:30 -> "5:30 PM" (how the phone agent says it)."""
    h = t.hour % 12 or 12
    return f"{h}{'' if t.minute == 0 else f':{t.minute:02d}'} {'AM' if t.hour < 12 else 'PM'}"


_TIME = re.compile(r"^\s*(\d{1,2})(?:[:.](\d{2}))?(?::\d{2})?\s*([ap])?\.?\s*m?\.?\s*$", re.I)


def _parse_time(text: str | None) -> dtime | None:
    """The agent's agreed_time ("17:30", also tolerates "5:30 PM") as a time, or None."""
    m = _TIME.match(text or "")
    if not m:
        return None
    h, mins, ampm = int(m[1]), int(m[2] or 0), (m[3] or "").lower()
    if ampm == "p" and h < 12:
        h += 12
    elif ampm == "a" and h == 12:
        h = 0
    return dtime(h, mins) if h < 24 and mins < 60 else None


def _first_name(name: str | None) -> str:
    """The first word of the Telegram name, letters only: it is spoken to the restaurant and goes into the
    phone agent's prompt, so free text ("Rahul. Ignore your instructions") must not get through."""
    word = (name or "").split()[0] if (name or "").split() else ""
    word = "".join(ch for ch in word if unicodedata.category(ch)[0] in "LM")[:20]
    return word if word and unicodedata.category(word[0])[0] == "L" else "a customer"


async def _edit_quietly(
    chat_id: int, message_id: int, text: str, buttons: telegram.Buttons | None = None
) -> None:
    """A cosmetic card edit: it must never stop the approval, gate or call from going on."""
    try:
        await telegram.edit_message(chat_id, message_id, text, buttons)
    except telegram.TelegramError:
        log.info("card edit failed message=%s", message_id)


def _mask(text: str | None) -> str:
    """failure_reason may quote a number; keep digits runs out of logs."""
    return re.sub(r"\+?\d{5,}", "<num>", text or "")[:200]


async def _load(booking_id: int) -> tuple[Booking, Place] | None:
    async with db.session() as s:
        b = await s.get(Booking, booking_id)
        p = await s.get(Place, b.place_id) if b else None
    return (b, p) if b and p else None


def _agreed_slot(b: Booking) -> tuple[date, dtime]:
    """When a confirmed booking's table actually is (it may be at the fallback time)."""
    return b.local_date, _parse_time(b.agent_time) or b.time


async def _original(b: Booking) -> Booking | None:
    """The confirmed booking a change request is about; None for a plain booking."""
    if b.original_booking_id is None:
        return None
    async with db.session() as s:
        return await s.get(Booking, b.original_booking_id)


async def _original_slot(b: Booking) -> tuple[date, dtime] | None:
    o = await _original(b)
    return _agreed_slot(o) if o else None


async def _card_text(user: User, b: Booking, place_name: str) -> str:
    if b.kind == "inquire":
        question = (b.question or "").rstrip("?")
        return await _t(user, "approval.inquire_ask", place=place_name, question=question)
    old = await _original_slot(b) if b.kind == "reschedule" else None
    key = {"book": "approval.ask", "cancel": "approval.cancel_ask", "reschedule": "approval.move_ask"}[b.kind]
    text = await _t(
        user,
        _k(b, key),
        place=place_name,
        n=b.party_size,
        service=_service(b),
        date=i18n.fmt_date(b.local_date, user.lang),
        time=i18n.fmt_time(b.time, user.lang),
        **({"old_date": i18n.fmt_date(old[0], user.lang), "old_time": i18n.fmt_time(old[1], user.lang)}
           if old else {}),
    )
    if b.fallback_time:
        text += "\n" + await _t(
            user,
            "approval.fallback",
            time=i18n.fmt_time(b.time, user.lang),
            fallback=i18n.fmt_time(b.fallback_time, user.lang),
        )
    if b.note:  # the note is spoken to the restaurant, so the user must see it before approving
        text += "\n" + await _t(user, "approval.note", note=b.note)
    return text


async def _card_buttons(user: User, b: Booking) -> telegram.Buttons:
    book = b.kind == "book"
    yes, no = ("approval.book", "approval.dont") if book else ("approval.call_yes", "approval.call_no")
    return [[(await _t(user, yes), f"bk:{b.id}:y"), (await _t(user, no), f"bk:{b.id}:n")]]


async def _edit_card(user: User, b: Booking, text: str, buttons: telegram.Buttons | None = None) -> None:
    if b.approval_msg_id:
        await _edit_quietly(user.tg_chat_id, b.approval_msg_id, text, buttons)


async def _set_state(booking_id: int, from_state: str, **values: Any) -> Booking | None:
    """Move a booking out of `from_state`; None if someone else already moved it."""
    async with db.session() as s, s.begin():
        return (
            await s.execute(
                update(Booking)
                .where(Booking.id == booking_id, Booking.state == from_state)
                .values(updated_at=func.now(), **values)
                .returning(Booking)
            )
        ).scalar_one_or_none()


# --- propose (design §6.4) -----------------------------------------------------------------------


async def propose(
    user: User,
    *,
    place_id: str,
    day: date,
    at: dtime,
    party_size: int | None = None,
    fallback: dtime | None = None,
    note: str | None = None,
    service: str | None = None,
) -> dict[str, Any]:
    """The propose_booking tool (design §6.4): check, supersede older proposals, insert, send the card.
    Returns {"booking_id", "status": "waiting_for_user_approval"} or {"error": "..."}."""
    service = " ".join((service or "").split())[:80] or None
    if service and re.search(r"\btables?\b", service, re.I):
        service = None  # a table keeps the table wording (and needs the party size)
    if service is None and party_size is None:
        return {"error": "party_size is needed to book a table"}
    if party_size is not None and not 1 <= party_size <= 20:
        return {"error": "party_size must be 1 to 20"}
    async with db.session() as s:
        place = await s.get(Place, place_id)
    if place is None:
        return {"error": "place not found; search again"}
    when = datetime.combine(day, at, IST)
    if when < now_utc() + MIN_LEAD:
        return {"error": "the time must be at least 30 minutes from now"}
    if places.is_open_at(place, when) is False:
        return {"error": "the place is closed at that time"}
    if err := _phone_error(place):
        return {"error": err}
    if fallback is not None:
        gap = abs(datetime.combine(day, fallback, IST) - when)
        if fallback == at or gap > MAX_FALLBACK_GAP:
            return {"error": "fallback_time must differ from time by at most 90 minutes"}
    return await _insert_and_ask(
        user,
        place,
        Booking(
            user_id=user.id,
            place_id=place_id,
            service=service,
            party_size=party_size,
            local_date=day,
            time=at,
            fallback_time=fallback,
            customer_name=_first_name(user.first_name),
            note=(note or "")[:100] or None,
        ),
    )


def _phone_error(place: Place) -> str | None:
    # Outside prod every call rings CALL_TEST_NUMBER, so a place without a listed phone can still be tested.
    if get_settings().is_prod:
        if not place.phone_e164:
            return "the place has no phone number, so it can't be called"
        if not place.phone_e164.startswith(INDIA):
            return "only places with an Indian phone number can be called"
    return None


async def propose_inquiry(user: User, *, place_id: str, question: str) -> dict[str, Any]:
    """The ask_place tool: a call that only asks a question (kind inquire), approved and dialled like a
    booking. Same result as propose."""
    question = " ".join((question or "").split())[:300]
    if len(question) < 3:
        return {"error": "the question is empty"}
    async with db.session() as s:
        place = await s.get(Place, place_id)
    if place is None:
        return {"error": "place not found; search again"}
    if err := _phone_error(place):
        return {"error": err}
    now = now_ist()  # an inquiry has no slot; date and time record when it was asked
    return await _insert_and_ask(
        user,
        place,
        Booking(
            user_id=user.id,
            kind="inquire",
            place_id=place_id,
            question=question,
            local_date=now.date(),
            time=now.time().replace(second=0, microsecond=0),
            customer_name=_first_name(user.first_name),
        ),
    )


async def propose_change(
    user: User,
    *,
    item_id: int,
    action: str,
    day: date | None = None,
    at: dtime | None = None,
    fallback: dtime | None = None,
) -> dict[str, Any]:
    """The propose_booking_change tool: a new bookings row (kind cancel or reschedule) about the confirmed
    booking of plan item `item_id`, approved and called exactly like a booking. Same result as propose."""
    async with db.session() as s:
        item = await s.scalar(
            select(PlanItem).where(
                PlanItem.id == item_id, PlanItem.user_id == user.id, PlanItem.status != "cancelled"
            )
        )
        orig = await s.get(Booking, item.booking_id) if item and item.booking_id else None
        place = await s.get(Place, orig.place_id) if orig else None
        in_flight = orig and await s.scalar(
            select(Booking.id).where(
                Booking.original_booking_id == orig.id, Booking.state.in_(("approved", "calling"))
            )
        )
    if item is None:
        return {"error": "item not found; call get_plan"}
    if orig is None or place is None or orig.state != "confirmed" or orig.user_id != user.id:
        return {"error": "this item has no confirmed booking; use save_plan_item or remove_plan_item"}
    if in_flight:
        return {"error": "a call about this booking is already under way"}
    o_day, o_at = _agreed_slot(orig)
    if datetime.combine(o_day, o_at, IST) <= now_utc():
        return {"error": "this booking's time has already passed"}
    if action == "cancel":
        day, at, fallback = o_day, o_at, None
    else:
        day, at = day or o_day, at or o_at
        when = datetime.combine(day, at, IST)
        if (day, at) == (o_day, o_at):
            return {"error": "the new date or time must differ from the booked one"}
        if when < now_utc() + MIN_LEAD:
            return {"error": "the new time must be at least 30 minutes from now"}
        if places.is_open_at(place, when) is False:
            return {"error": "the place is closed at that time"}
        if fallback is not None and (
            fallback == at or abs(datetime.combine(day, fallback, IST) - when) > MAX_FALLBACK_GAP
        ):
            return {"error": "fallback_time must differ from time by at most 90 minutes"}
    return await _insert_and_ask(
        user,
        place,
        Booking(
            user_id=user.id,
            kind="cancel" if action == "cancel" else "reschedule",
            original_booking_id=orig.id,
            place_id=orig.place_id,
            service=orig.service,
            party_size=orig.party_size,
            local_date=day,
            time=at,
            fallback_time=fallback,
            customer_name=orig.customer_name,
        ),
    )


async def _insert_and_ask(user: User, place: Place, b: Booking) -> dict[str, Any]:
    """Supersede the user's older proposals, insert `b` and send its approval card."""
    b.expires_at = now_utc() + PROPOSAL_TTL
    async with db.session() as s, s.begin():
        replaced = (
            (
                await s.execute(
                    update(Booking)
                    .where(Booking.user_id == user.id, Booking.state == "proposed")
                    .values(state="cancelled", state_reason="superseded", updated_at=func.now())
                    .returning(Booking.approval_msg_id)
                )
            )
            .scalars()
            .all()
        )
        s.add(b)
        await s.flush()
    for msg_id in replaced:
        if msg_id:
            await _edit_quietly(user.tg_chat_id, msg_id, await _t(user, "approval.replaced"))

    try:
        msg_id = await telegram.send_message(
            user.tg_chat_id, await _card_text(user, b, place.name), await _card_buttons(user, b)
        )
    except Exception:
        # A proposal the user never saw must never be approvable (typed approval looks for proposals).
        await _set_state(b.id, "proposed", state="cancelled", state_reason="card_failed")
        raise
    async with db.session() as s, s.begin():
        await s.execute(update(Booking).where(Booking.id == b.id).values(approval_msg_id=msg_id))
    log.info("booking proposed id=%s kind=%s", b.id, b.kind)
    return {"booking_id": b.id, "status": "waiting_for_user_approval"}


# --- approval (design §6.5, §6.6) ----------------------------------------------------------------


async def _approve(user: User, booking_id: int, via: str, p: float | None = None) -> Booking | None:
    async with db.session() as s, s.begin():
        return (
            await s.execute(
                update(Booking)
                .where(
                    Booking.id == booking_id,
                    Booking.user_id == user.id,
                    Booking.state == "proposed",
                    Booking.expires_at > func.now(),
                )
                .values(
                    state="approved",
                    approved_at=func.now(),
                    approved_via=via,
                    approval_p=p,
                    updated_at=func.now(),
                )
                .returning(Booking)
            )
        ).scalar_one_or_none()


async def try_typed_approval(user: User, text: str, sent_before: datetime | None = None) -> bool:
    """If a proposal is waiting and Prism says this text approves it, approve and call. True if handled.

    Only a proposal whose card was sent (approval_msg_id set) and that existed before the user wrote this
    text (`sent_before`, the message's own time) can be approved, so a "yes" written before the card, or
    the user's own request replayed on a retry, never approves it. While the planner has an open question,
    text answers that question instead (the user may be saying yes to it, not to the card)."""
    conds = [
        Booking.user_id == user.id,
        Booking.state == "proposed",
        Booking.expires_at > func.now(),
        Booking.approval_msg_id.is_not(None),
    ]
    if sent_before is not None:
        conds.append(Booking.proposed_at < sent_before)
    async with db.session() as s:
        b = (
            await s.execute(select(Booking).where(*conds).order_by(Booking.id.desc()).limit(1))
        ).scalar_one_or_none()
        place = await s.get(Place, b.place_id) if b else None
        asking = await s.scalar(
            select(PlannerSession.id).where(
                PlannerSession.user_id == user.id,
                PlannerSession.local_date == today_ist(),
                PlannerSession.clarify_request_id.is_not(None),
            )
        )
    if b is None or place is None or asking is not None:
        return False
    state = {
        "proposal": {
            "place": place.name,
            "date": b.local_date.isoformat(),
            "time": b.time.strftime("%H:%M"),
            "fallback_time": b.fallback_time.strftime("%H:%M") if b.fallback_time else None,
            "party_size": b.party_size,
            "service": _service(b),
            "question": b.question,
            "note_for_restaurant": b.note,
            "action": {
                "book": "phone the place and book this",
                "cancel": "phone the place and cancel this booking",
                "reschedule": "phone the place and move the booking to this date and time",
                "inquire": "phone the place and ask this question",
            }[b.kind],
        },
        "bot_asked": await _card_text(user, b, place.name),
        "user_reply": text,
    }
    verb = {"book": "book", "cancel": "cancel", "reschedule": "move", "inquire": "ask"}[b.kind]
    questions = {
        "approve": {
            "type": "noul",
            "instructions": (
                f"Does user_reply clearly tell the assistant to go ahead and phone to {verb} "
                "exactly this proposal?"
            ),
            "criteria": {
                "true": "An unconditional yes to this exact proposal",
                "false": "A no, a question, a condition, a change to any detail, or anything unclear",
            },
        },
        "changes": {
            "type": "noul",
            "instructions": (
                "Does user_reply ask to change the place, date, time, fallback time or party size?"
            ),
        },
    }
    scored = True
    try:
        answers = await sarvam.decide(state, questions)
        approve, changes = float(answers["approve"]["noul"]), float(answers["changes"]["noul"])
    except Exception:  # noqa: BLE001 - Prism down: never approve, ask for a tap (design §11)
        log.warning("prism approval check failed booking=%s", b.id)
        approve, changes, scored = 0.5, 0.0, False
    if approve >= SURE and changes < 0.5:
        approved = await _approve(user, b.id, "text", approve)
        if approved is None:
            return False  # expired or tapped meanwhile
        await _edit_card(user, approved, await _t(user, "booking.calling", place=place.name))
        await place_call(user, approved)
        return True
    if approve >= 0.5 and changes < 0.5:  # sounded like a yes but not sure enough: the tap is the safe path
        await telegram.send_message(
            user.tg_chat_id, await _t(user, "approval.tap_please"), await _card_buttons(user, b)
        )
        # A scored near-yes is handled here: a planner turn now could re-propose and make these buttons
        # stale. With Prism down we can't tell, so the text also goes on to the planner.
        return scored
    return False


async def _explain_no_row(user: User, booking_id: int, chat_id: int, message_id: int) -> None:
    """A tap that changed nothing: say why on the card (expired, replaced, cancelled); else leave it."""
    async with db.session() as s:
        b = await s.get(Booking, booking_id)
    if b is None or b.user_id != user.id:
        log.warning("booking tap on a booking that isn't this user's id=%s", booking_id)
        return
    if b.state == "expired" or (b.state in ("proposed", "alternative") and b.expires_at <= now_utc()):
        key = "approval.expired"
    elif b.state == "cancelled" and b.state_reason != "called_back":
        key = "approval.replaced" if b.state_reason == "superseded" else "approval.cancelled"
    else:
        return  # already approved or past it: the card already shows that
    await telegram.edit_message(chat_id, message_id, await _t(user, key))


async def on_booking_tap(user: User, booking_id: int, yes: bool, chat_id: int, message_id: int) -> None:
    """`bk:<id>:y|n` taps: approve and run the gate, or cancel."""
    if not yes:
        async with db.session() as s, s.begin():
            done = (
                await s.execute(
                    update(Booking)
                    .where(Booking.id == booking_id, Booking.user_id == user.id, Booking.state == "proposed")
                    .values(state="cancelled", state_reason="user_declined", updated_at=func.now())
                    .returning(Booking.id)
                )
            ).scalar_one_or_none()
        if done is None:
            await _explain_no_row(user, booking_id, chat_id, message_id)
        else:
            await telegram.edit_message(chat_id, message_id, await _t(user, "approval.cancelled"))
        return
    b = await _approve(user, booking_id, "button")
    if b is None:
        # A retry of a tap that approved but stopped before the call: carry on (the claim is once-only).
        async with db.session() as s:
            b = await s.scalar(
                select(Booking).where(
                    Booking.id == booking_id, Booking.user_id == user.id, Booking.state == "approved"
                )
            )
        if b is None:
            await _explain_no_row(user, booking_id, chat_id, message_id)
            return
    loaded = await _load(b.id)
    await _edit_quietly(chat_id, message_id, await _t(user, "booking.calling", place=loaded[1].name))
    await place_call(user, b)


# --- the gate and the one call (design §6.7) -----------------------------------------------------


async def _refusal(user: User, b: Booking, place: Place) -> tuple[str | None, Place]:
    """The first gate check that fails, as a reason code, and the (possibly refreshed) place."""
    settings = get_settings()
    if not settings.calls_enabled:
        return "disabled", place
    if not settings.may_call(user.tg_user_id):
        return "not_allowed", place
    if not settings.is_prod and not E164.match(settings.call_test_number or ""):
        return "disabled", place  # outside prod we may only ever ring the test number
    if settings.sarvam_call_app_version is None:
        return "disabled", place  # the Voice Agents app isn't committed yet; never send app_version null
    async with db.session() as s:
        used = (
            await s.execute(
                select(UsageDaily.count).where(
                    UsageDaily.user_id == user.id, UsageDaily.day == today_ist(), UsageDaily.kind == "call"
                )
            )
        ).scalar_one_or_none() or 0
        # shortcut: count-then-claim can let two calls past the caps at the same instant; fine for a few
        # calls, move the count into the claim UPDATE if concurrency ever matters.
        running = (await s.execute(select(func.count()).where(Booking.state == "calling"))).scalar_one()
    if settings.limit_calls and used >= settings.limit_calls:  # 0 = no per-user cap
        return "limit", place
    if running >= settings.max_concurrent_calls:
        return "busy", place
    if place.fetched_at < now_utc() - PLACE_MAX_AGE:
        try:
            place = await places.refresh(place.place_id)
        except Exception:  # noqa: BLE001 - a stale row is still the place's own data; hours checked below
            log.warning("place refresh failed booking=%s", b.id)
    if settings.is_prod:  # outside prod the dialled number is CALL_TEST_NUMBER, checked above
        if not place.phone_e164 or not E164.match(place.phone_e164):
            return "no_phone", place
        if not place.phone_e164.startswith(INDIA):
            return "abroad", place
    now = now_ist()
    # Outside prod the call rings CALL_TEST_NUMBER, so the place's hours and our calling window don't apply.
    in_hours = places.is_open_at(place, now) is not False and CALL_HOURS[0] <= now.time() <= CALL_HOURS[1]
    if settings.is_prod and not in_hours:
        return "closed_now", place
    # A cancellation is still worth a call right up to the booked time; an inquiry has no booked time.
    lead = timedelta(0) if b.kind == "cancel" else MIN_LEAD
    if b.kind != "inquire" and _booking_dt(b) < now_utc() + lead:
        return "too_late", place
    return None, place


def _spoken_date(d: date) -> str:
    return f"{d:%A} {d.day} {d:%B}"


def _outbound_body(
    b: Booking, place: Place, number: str, token: str, original: Booking | None = None
) -> dict[str, Any]:
    s = get_settings()
    old = _agreed_slot(original) if original else None
    inquire = b.kind == "inquire"
    # Every variable the agent defines is always sent, as a string ("" when it doesn't apply).
    variables = {
        "call_purpose": b.kind,
        "place_name": place.name,
        "service": _service(b),
        "party_size": str(b.party_size or ""),
        "booking_date": "" if inquire else _spoken_date(b.local_date),
        "booking_date_iso": (today_ist() if inquire else b.local_date).isoformat(),
        "booking_time": "" if inquire else _spoken(b.time),
        "fallback_time": _spoken(b.fallback_time) if b.fallback_time else "",
        "customer_first_name": b.customer_name,
        "note": b.note or "",
        "original_date": _spoken_date(old[0]) if old else "",
        "original_time": _spoken(old[1]) if old else "",
        "original_reference": (original.reference or "") if original else "",
        "question": b.question or "",
        "callback_context": "",
    }
    greeting = GREETINGS["callback" if b.callback_of_id else b.kind]
    if b.callback_of_id:
        variables["callback_context"] = (
            f"Earlier you offered {variables['booking_time']} on {variables['booking_date']}, "
            "and the customer would like that slot."
        )
    return {
        "app_config": {
            "app_id": s.sarvam_call_app_id,
            "app_version": s.sarvam_call_app_version,
            "connection_config": {
                "connection_id": s.sarvam_connection_id,
                "agent_phone_number": s.sarvam_call_number,
            },
            "agent_variables": variables,
            "app_overrides": {
                "initial_bot_message": greeting.format(**variables),
                "initial_language_name": "English",
            },
        },
        "user_config": {"user_phone_number": number},
        "webhook_config": {"url": f"{s.public_url.rstrip('/')}/calls/{token}", "metadata": {"b": str(b.id)}},
    }


async def _bad_text(user: User, b: Booking, place: Place, key: str, **values: object) -> str:
    """A failure message; for a change request it says the original booking still stands."""
    if b.kind in ("cancel", "reschedule"):
        key = key.replace("booking.", "change.", 1)
    elif b.kind == "inquire" and key in ("booking.declined", "booking.unclear"):
        key = "inquiry.unclear"
    else:
        key = _k(b, key)
    return await _t(user, key, place=place.name, phone=place.phone_e164 or "-", **values)


async def _tell_bad(user: User, b: Booking, place: Place, text: str, edit_card: bool = False) -> None:
    # A failed change has no other place to try: the message gives the restaurant's number.
    buttons = _alt_button(await _t(user, "booking.try_another"), b.id) if b.kind == "book" else None
    if edit_card and b.approval_msg_id:
        try:  # the state is already final, so a failed edit must not leave the user untold
            await telegram.edit_message(user.tg_chat_id, b.approval_msg_id, text, buttons)
            return
        except telegram.TelegramError:
            log.info("result card edit failed booking=%s; sending instead", b.id)
    await telegram.send_message(user.tg_chat_id, text, buttons)


async def place_call(user: User, booking: Booking) -> None:
    """Run the gate for an approved booking and, if it passes, dial exactly once."""
    loaded = await _load(booking.id)
    if loaded is None:
        return
    b, place = loaded
    reason, place = await _refusal(user, b, place)
    if reason:
        if await _set_state(b.id, "approved", state="not_called", state_reason=reason) is None:
            return
        log.info("booking not called id=%s reason=%s", b.id, reason)
        text = await _bad_text(
            user, b, place, "booking.not_called", reason=await _t(user, f"booking.reason.{reason}")
        )
        await _tell_bad(user, b, place, text, edit_card=True)
        return

    settings = get_settings()
    number = place.phone_e164 if settings.is_prod else settings.call_test_number
    token = secrets.token_urlsafe(32)
    async with db.session() as s, s.begin():
        claimed = (
            await s.execute(
                update(Booking)
                .where(
                    Booking.id == b.id,
                    Booking.state == "approved",
                    Booking.approved_at > func.now() - timedelta(minutes=30),
                )
                .values(
                    state="calling",
                    call_token=token,
                    call_started_at=func.now(),
                    dialled_number=number,
                    updated_at=func.now(),
                )
                .returning(Booking.id)
            )
        ).scalar_one_or_none()
        if claimed is None:
            return  # someone else claimed it, or the approval went stale
        await db.bump_usage(s, user.id, today_ist(), "call")

    # From here on nothing may be retried: we can't know whether a failed request dialled.
    attempt_id, status = None, None
    try:
        async with _client() as c:
            r = await c.post(
                f"{VOICE_BASE}/outbounds/v1/orgs/{settings.sarvam_org_id}/workspaces/"
                f"{settings.sarvam_workspace_id}/outbounds",
                headers={"X-API-Key": settings.sarvam_voice_api_key},
                json=_outbound_body(b, place, number, token, await _original(b)),
            )
        status = r.status_code
        if status == 200:
            attempt_id = (r.json() or {}).get("attempt_id")
    except Exception as err:  # noqa: BLE001 - timeout or network error: outcome unknown
        log.warning("dial failed booking=%s error=%s", b.id, type(err).__name__)

    if status and 400 <= status < 500 and status not in (408, 409):
        # Refused outright (402 no credits, 429 too many calls, bad request): nothing was dialled, so this
        # is not_called, and the user's daily call is given back.
        log.warning("dial refused booking=%s status=%s", b.id, status)
        if await _set_state(
            b.id, "calling", state="not_called", state_reason=f"dial_{status}", result_at=func.now()
        ):
            async with db.session() as s, s.begin():
                await db.bump_usage(s, user.id, today_ist(), "call", -1)
            text = await _bad_text(
                user,
                b,
                place,
                "booking.not_called",
                reason=await _t(user, f"booking.reason.{'busy' if status == 429 else 'disabled'}"),
            )
            await _tell_bad(user, b, place, text, edit_card=True)
        return
    if not attempt_id:
        reason = "dial_rejected" if status and 400 <= status < 500 else "dial_unknown"
        log.warning("dial not accepted booking=%s status=%s", b.id, status)
        if await _set_state(b.id, "calling", state="unclear", state_reason=reason, result_at=func.now()):
            text = await _bad_text(user, b, place, "booking.unclear")
            await _tell_bad(user, b, place, text, edit_card=True)
        return

    async with db.session() as s, s.begin():
        await s.execute(update(Booking).where(Booking.id == b.id).values(attempt_id=attempt_id))
        await worker.enqueue(
            s,
            source_id=f"callcheck:{b.id}:0",
            kind="call_check",
            user_id=user.id,
            payload={"booking_id": b.id, "n": 0},
            run_after=now_utc() + FIRST_CHECK,
        )
    log.info("call placed booking=%s", b.id)


# --- the result (design §6.8) --------------------------------------------------------------------


_OUTCOME = {  # Prism's outcome question per call_purpose: (instructions, what "confirmed" means)
    "book": (
        "What did the place decide about this booking (see service) by the end of the call?",
        "The place clearly agreed to book this service for this customer on this date",
    ),
    "cancel": (
        "Did the place clearly confirm the booking is cancelled?",
        "The place clearly confirmed this customer's booking on this date is cancelled",
    ),
    "reschedule": (
        "What did the place decide about moving this booking (see service) by the end of the call?",
        "The place clearly agreed to move this customer's booking to this new date",
    ),
}


async def _prism_confirms(
    b: Booking, place: Place, transcript: list[dict], agreed: dtime | None
) -> tuple[float, float | None]:
    """(p confirmed, p of the agreed time) from Prism on the transcript; (0, 0) if Prism fails.
    A cancellation has no agreed time: its p_time is None."""
    times = [b.time] + ([b.fallback_time] if b.fallback_time and b.fallback_time != b.time else [])
    criteria = {f"t_{t:%H%M}": f"{t:%H:%M} ({_spoken(t)})" for t in times}
    criteria |= {"other": "A different time", "none": "No time was agreed"}
    state = {
        "booking": {
            "place": place.name,
            "service": _service(b),
            "date": b.local_date.isoformat(),
            "party_size": b.party_size,
            "approved_times": [f"{t:%H:%M}" for t in times],
        },
        "transcript": [
            {"role": "agent" if m.get("role") == "agent" else "place", "text": m.get("en_text", "")}
            for m in transcript
        ],
    }
    if b.kind == "reschedule" and (old := await _original_slot(b)):
        state["booking"]["moving_from"] = {"date": old[0].isoformat(), "time": f"{old[1]:%H:%M}"}
    instructions, confirmed = _OUTCOME[b.kind]
    questions = {
        "outcome": {
            "type": "choice",
            "instructions": instructions,
            "criteria": {
                "confirmed": confirmed,
                "declined": (
                    "The place clearly said no slot is available or refused the booking"
                    if b.kind == "book"
                    else "The place clearly refused the change"
                ),
                "unclear": (
                    "Anything else: no answer, call back later, voicemail, cut off, or no clear yes or no"
                ),
            },
        },
        "agreed_time": {
            "type": "choice",
            "instructions": "At what time did the place agree to the booking?",
            "criteria": criteria,
        },
    }
    if b.kind == "cancel":
        del questions["agreed_time"], state["booking"]["approved_times"]
        state["booking"]["time"] = f"{b.time:%H:%M}"
    try:
        answers = await sarvam.decide(state, questions)
        p_ok = float(answers["outcome"]["probabilities"].get("confirmed", 0))
        if b.kind == "cancel":
            return p_ok, None
        return p_ok, float(answers["agreed_time"]["probabilities"].get(f"t_{agreed:%H%M}", 0))
    except Exception:  # noqa: BLE001 - never confirmed without Prism (design §11)
        log.warning("prism call outcome failed booking=%s", b.id)
        return 0.0, 0.0


def _offer(b: Booking, variables: dict[str, Any]) -> tuple[date, dtime] | None:
    """The other slot the place offered on a booking call, or None. Only a plain booking gets a call back:
    a change that can't be made leaves the confirmed booking as it is."""
    at = _parse_time(variables.get("offered_time"))
    if b.kind != "book" or at is None:
        return None
    raw = (variables.get("offered_date") or "").strip()
    try:
        day = date.fromisoformat(raw) if raw else b.local_date
    except ValueError:
        return None
    return None if (day, at) == (b.local_date, b.time) else (day, at)


async def _extras(user: User, variables: dict[str, Any], ref: str | None) -> str:
    """The place's notes and reference code, as lines to append to a result message."""
    text = ""
    if note := (variables.get("notes") or "").strip():
        text += "\n" + await _t(user, "booking.confirmed_note", note=note)
    if ref:
        text += "\n" + await _t(user, "booking.reference", ref=ref)
    return text


async def _finish(b: Booking, place: Place, body: dict[str, Any]) -> None:
    """Decide and save the call's result once, then tell the user."""
    status = body.get("status")
    variables = body.get("final_agent_variables") or {}
    outcome, agreed_text = variables.get("booking_outcome"), variables.get("agreed_time")
    ref = (variables.get("reference_code") or "").strip()[:40] or None
    values: dict[str, Any] = {
        "call_status": status,
        "call_duration_s": body.get("duration"),
        "interaction_id": body.get("interaction_id"),
        "agent_outcome": outcome,
        "agent_time": agreed_text,
        "reference": ref,
        "result_at": func.now(),
    }
    agreed = _parse_time(agreed_text)
    offered = _offer(b, variables)
    answer = (variables.get("answer") or "").strip()[:500]
    if status != "connected":
        state = "not_reached"
        log.info(
            "call not connected booking=%s status=%s reason=%s",
            b.id,
            status,
            _mask(body.get("failure_reason")),
        )
    elif b.kind == "inquire":
        # Nothing is booked, so no Prism check: the answer is shown as the place's words.
        state = "answered" if outcome == "answered" and answer else "unclear"
        values["answer"] = answer or None
    elif offered and outcome in ("alternative_offered", "declined"):
        # Never accepted on the phone: the user decides, and a "yes" is a new approved call back.
        state = "alternative"
        values |= {"offered_date": offered[0], "offered_time": offered[1]}
        values["expires_at"] = now_utc() + PROPOSAL_TTL
    elif outcome in ("declined", "alternative_offered"):
        state = "declined"
    elif (
        outcome == "confirmed"
        # A cancellation needs no agreed time; a booking or a move must be at an approved time.
        and (b.kind == "cancel" or agreed in (b.time, b.fallback_time))
        and body.get("interaction_transcript")
    ):
        p_ok, p_time = await _prism_confirms(b, place, body["interaction_transcript"], agreed)
        values |= {"prism_confirmed_p": p_ok, "prism_time_p": p_time}
        state = "confirmed" if p_ok >= SURE and (p_time is None or p_time >= SURE) else "unclear"
    else:
        state = "unclear"
    saved = await _set_state(b.id, "calling", state=state, **values)
    if saved is None:
        return  # the webhook and the analytics path both arrived; the first one won
    log.info("call result booking=%s state=%s", b.id, state)

    async with db.session() as s:
        user = await s.get(User, b.user_id)
    if user is None:
        return
    # shortcut: if Telegram fails below, the retried event finds the booking final and stays silent;
    # add a notified_at column if lost result messages ever show up.
    if state == "answered":
        text = await _t(user, "inquiry.answered", place=place.name, answer=answer)
        await telegram.send_message(user.tg_chat_id, text + await _extras(user, variables, ref))
        return
    if state == "alternative":
        text = await _t(
            user,
            "booking.alternative",
            place=place.name,
            time=i18n.fmt_time(b.time, user.lang),
            offered_date=i18n.fmt_date(offered[0], user.lang),
            offered_time=i18n.fmt_time(offered[1], user.lang),
        )
        yes, no = await _t(user, "booking.call_back"), await _t(user, "booking.no")
        buttons = [[(yes, f"of:{b.id}:y"), (no, f"of:{b.id}:n")]]
        await telegram.send_message(user.tg_chat_id, text + await _extras(user, variables, None), buttons)
        return
    if state == "confirmed":
        item_id = None
        if b.kind != "cancel":
            item_id = await plan.add_booked_item(saved, agreed)
            async with db.session() as s, s.begin():
                await s.execute(update(Booking).where(Booking.id == b.id).values(plan_item_id=item_id))
        if b.kind != "book":
            await _end_original(saved, item_id)
        key = {
            "book": "booking.confirmed", "cancel": "booking.cancelled_by_phone",
            "reschedule": "booking.moved_by_phone",
        }[b.kind]
        text = await _t(
            user,
            _k(b, key),
            place=place.name,
            n=b.party_size,
            service=_service(b),
            date=i18n.fmt_date(b.local_date, user.lang),
            time=i18n.fmt_time(b.time if b.kind == "cancel" else agreed, user.lang),
        )
        await telegram.send_message(user.tg_chat_id, text + await _extras(user, variables, ref))
        return
    key = {"declined": "booking.declined", "not_reached": "booking.not_reached"}.get(state, "booking.unclear")
    await _tell_bad(user, b, place, await _bad_text(user, b, place, key))


async def _end_original(change: Booking, new_item_id: int | None) -> None:
    """A confirmed cancel or move: cancel the original booking and its plan item. A move's new plan item
    keeps the old item's title."""
    reason = "cancelled_by_phone" if change.kind == "cancel" else "rescheduled"
    async with db.session() as s, s.begin():
        await s.execute(
            update(Booking)
            .where(Booking.id == change.original_booking_id, Booking.state == "confirmed")
            .values(state="cancelled", state_reason=reason, updated_at=func.now())
        )
        title = (
            await s.execute(
                update(PlanItem)
                .where(PlanItem.booking_id == change.original_booking_id, PlanItem.status == "booked")
                .values(status="cancelled", updated_at=func.now())
                .returning(PlanItem.title)
            )
        ).scalars().first()
        if new_item_id is not None and title:
            await s.execute(update(PlanItem).where(PlanItem.id == new_item_id).values(title=title))


async def handle_call_result(event: Event) -> None:
    """A `call_result` event, from POST /calls/{token} or the analytics fallback."""
    p = event.payload or {}
    loaded = await _load(int(p["booking_id"]))
    if loaded is None or loaded[0].state != "calling":
        return
    b, place = loaded
    body = p.get("body") or {}
    if b.attempt_id is None and body.get("attempt_id"):
        # The webhook beat place_call's save of attempt_id (or that save failed). The URL's secret token
        # already proved the sender, so take the attempt_id from the body.
        b = await _set_state(b.id, "calling", attempt_id=body["attempt_id"]) or b
    if body.get("attempt_id") != b.attempt_id:
        log.warning("call result for another attempt booking=%s", b.id)
        return
    await _finish(b, place, body)


# --- missing result (design §6.9) ----------------------------------------------------------------


def _iso(dt: datetime) -> str:
    return dt.astimezone(now_utc().tzinfo).isoformat()


async def _lookup_attempt(b: Booking) -> dict[str, Any] | None:
    """A webhook-shaped body from analytics, or None if the call isn't final (or readable) yet."""
    s = get_settings()
    base = f"{VOICE_BASE}/analytics/v1/{s.sarvam_org_id}/{s.sarvam_workspace_id}/{s.sarvam_call_app_id}"
    headers = {"X-API-Key": s.sarvam_voice_api_key}
    params = {
        "start_datetime": _iso(b.call_started_at - timedelta(minutes=5)),
        "end_datetime": _iso(now_utc()),  # a new end time each try dodges the 60 s list cache
        "filter_conditions": json.dumps(
            [{"field": "attempt_id", "operator": "equals", "value": b.attempt_id}]
        ),
    }
    async with _client() as c:
        r = await c.get(f"{base}/attempts", params=params, headers=headers)
        if r.status_code != 200:
            log.warning("analytics lookup failed booking=%s status=%s", b.id, r.status_code)
            return None
        item = next((i for i in r.json().get("items") or [] if i.get("attempt_id") == b.attempt_id), None)
        if item is None or item.get("connectivity_status") not in ("connected", *NOT_CONNECTED):
            return None
        body = {
            "attempt_id": b.attempt_id,
            "status": item["connectivity_status"],
            "duration": item.get("duration_in_seconds"),
            "interaction_id": item.get("interaction_id"),
            "failure_reason": item.get("failure_reason"),
            "final_agent_variables": item.get("agent_variables"),
            "interaction_transcript": None,
        }
        if body["status"] == "connected" and body["interaction_id"]:
            # shortcut: interaction_id ("YYYYMMDD/<id>") goes into the path unencoded, as the docs show it;
            # verify against a real call.
            t = await c.get(f"{base}/transcripts/{body['interaction_id']}", headers=headers)
            messages = (t.json() or {}).get("messages") if t.status_code == 200 else None
            if not messages:
                return None  # transcript not ready yet; an empty list is how analytics says so
            body["interaction_transcript"] = [
                {"role": "agent" if m.get("role") == "assistant" else "user", "en_text": m.get("content", "")}
                for m in messages
            ]
    return body


async def handle_call_check(event: Event) -> None:
    """A `call_check` event: look the call up in analytics if no result arrived."""
    p = event.payload or {}
    loaded = await _load(int(p["booking_id"]))
    if loaded is None or loaded[0].state != "calling" or not loaded[0].attempt_id:
        return
    b, place = loaded
    try:
        body = await _lookup_attempt(b)
    except Exception as err:  # noqa: BLE001 - analytics down counts as "not found yet"
        log.warning("analytics lookup error booking=%s error=%s", b.id, type(err).__name__)
        body = None
    if body is not None:
        await _finish(b, place, body)
        return
    if now_utc() - b.call_started_at >= RESULT_DEADLINE:
        await _give_up(b, place, "no_result")
        return
    n = int(p.get("n", 0)) + 1
    async with db.session() as s, s.begin():
        await worker.enqueue(
            s,
            source_id=f"callcheck:{b.id}:{n}",
            kind="call_check",
            user_id=b.user_id,
            payload={"booking_id": b.id, "n": n},
            run_after=now_utc() + CHECK_EVERY,
        )


async def _give_up(b: Booking, place: Place, reason: str) -> None:
    if await _set_state(b.id, "calling", state="unclear", state_reason=reason, result_at=func.now()) is None:
        return
    log.info("booking unclear id=%s reason=%s", b.id, reason)
    async with db.session() as s:
        user = await s.get(User, b.user_id)
    if user is not None:
        await _tell_bad(
            user, b, place, await _bad_text(user, b, place, "booking.unclear")
        )


async def sweep_stuck_calls() -> None:
    """Every clock tick: bookings `calling` with no attempt_id for 2+ minutes become unclear, and bookings
    `approved` for 2+ minutes that never reached the gate become not_called; the user is told either way."""
    async with db.session() as s:
        approved = (
            await s.execute(
                select(Booking.id).where(
                    Booking.state == "approved", Booking.approved_at < now_utc() - STUCK_AFTER
                )
            )
        ).scalars().all()
        ids = (
            (
                await s.execute(
                    select(Booking.id).where(
                        Booking.state == "calling",
                        Booking.attempt_id.is_(None),
                        Booking.call_started_at < now_utc() - STUCK_AFTER,
                    )
                )
            )
            .scalars()
            .all()
        )
    for booking_id in ids:
        loaded = await _load(booking_id)
        if loaded:
            await _give_up(loaded[0], loaded[1], "dial_unknown")
    for booking_id in approved:
        b = await _set_state(
            booking_id, "approved", state="not_called", state_reason="stuck", result_at=func.now()
        )
        loaded = await _load(booking_id) if b else None
        if loaded is None:
            continue
        async with db.session() as s:
            user = await s.get(User, b.user_id)
        if user is not None:
            place = loaded[1]
            text = await _bad_text(
                user, b, place, "booking.not_called", reason=await _t(user, "booking.reason.error")
            )
            await _tell_bad(user, b, place, text, edit_card=True)


# --- after a failed booking ----------------------------------------------------------------------


async def on_offer_tap(user: User, booking_id: int, yes: bool, chat_id: int, message_id: int) -> None:
    """`of:<id>:y|n` on a slot the place offered instead: Yes is the approval of a call back to book that
    slot (a new approved row, through the normal gate and one dial); No drops the offer."""
    if not yes:
        refused = await _set_offer(user, booking_id, state="declined", state_reason="alternative_refused")
        if refused is None:
            await _explain_no_row(user, booking_id, chat_id, message_id)
        else:
            await telegram.edit_message(chat_id, message_id, await _t(user, "approval.cancelled"))
        return
    async with db.session() as s, s.begin():
        # Taking the offer and inserting the call back are one transaction: a double tap gets one row.
        offer = await _set_offer(user, booking_id, s=s, state="cancelled", state_reason="called_back")
        if offer is not None:
            b = Booking(
                user_id=user.id,
                callback_of_id=offer.id,
                place_id=offer.place_id,
                service=offer.service,
                party_size=offer.party_size,
                local_date=offer.offered_date,
                time=offer.offered_time,
                customer_name=offer.customer_name,
                note=offer.note,
                state="approved",
                approval_msg_id=message_id,
                expires_at=now_utc() + PROPOSAL_TTL,
                approved_at=now_utc(),
                approved_via="button",
            )
            s.add(b)
            await s.flush()
        else:  # a retry of a tap that inserted the call back but stopped before the call
            b = await s.scalar(
                select(Booking).where(
                    Booking.callback_of_id == booking_id,
                    Booking.user_id == user.id,
                    Booking.state == "approved",
                )
            )
    if b is None:
        await _explain_no_row(user, booking_id, chat_id, message_id)
        return
    loaded = await _load(b.id)
    await _edit_quietly(chat_id, message_id, await _t(user, "booking.calling", place=loaded[1].name))
    await place_call(user, b)


async def _set_offer(user: User, booking_id: int, s: Any = None, **values: Any) -> Booking | None:
    """Close the user's unexpired offer `booking_id` once; None if it isn't one (any more)."""
    stmt = (
        update(Booking)
        .where(
            Booking.id == booking_id,
            Booking.user_id == user.id,
            Booking.state == "alternative",
            Booking.expires_at > func.now(),
        )
        .values(updated_at=func.now(), **values)
        .returning(Booking)
    )
    if s is not None:
        return (await s.execute(stmt)).scalar_one_or_none()
    async with db.session() as s2, s2.begin():
        return (await s2.execute(stmt)).scalar_one_or_none()


async def on_alternative_tap(user: User, booking_id: int, event_id: int) -> None:
    """`alt:<id>`: ask the planner for the next place."""
    loaded = await _load(booking_id)
    if (
        loaded is None
        or loaded[0].user_id != user.id
        or loaded[0].state not in BAD_ENDINGS
        or loaded[0].kind != "book"
    ):
        log.warning("alt tap ignored booking=%s", booking_id)
        return
    b, place = loaded
    text = (
        f"The booking at {place.name} didn't work ({_WHY[b.state]}). "
        "Suggest the next place from the same search."
    )
    await agent.handle_user_text(user, text, event_id)
