"""Plan items, clashes and the day plan (Day plan package; docs/design.md §6.4, §6.8 step 4, §6.12).

Every function acts only on rows owned by `user`; an item of another user is "not found".
Times are stored UTC; days and HH:MM values are IST.
"""

import logging
from datetime import date, datetime, timedelta
from datetime import time as dtime
from typing import Any

from sqlalchemy import select, update

from app import db, i18n, sarvam, telegram, worker
from app.config import get_settings
from app.db import Booking, Event, Place, PlanItem, User
from app.ist import IST, now_utc

log = logging.getLogger("plan")

DEFAULT_MINUTES = {"meal": 90, "haircut": 45}
OTHER_MINUTES = 60
TRAVEL_GAP = timedelta(minutes=30)
# Items the user sees in the plan: drafts (photo, untapped) and cancelled ones are not part of it.
VISIBLE = ("planned", "booked")
VOICE_MAX_CHARS = 2500
# A booked table is moved or cancelled only by a phone call the user approves, never silently.
BOOKED = "booked_table: use propose_booking_change to move or cancel it"


def _utc(day: date, t: dtime) -> datetime:
    return datetime.combine(day, t, IST)


def _hhmm(dt: datetime) -> str:
    return dt.astimezone(IST).strftime("%H:%M")


def _end(item: PlanItem) -> datetime:
    return item.ends_at or item.starts_at + timedelta(minutes=DEFAULT_MINUTES.get(item.kind, OTHER_MINUTES))


def _day_bounds(from_date: date, to_date: date) -> tuple[datetime, datetime]:
    return _utc(from_date, dtime(0)), _utc(to_date + timedelta(days=1), dtime(0))


def _booked_clause():
    return select(Booking.id).where(Booking.id == PlanItem.booking_id, Booking.state == "confirmed").exists()


def _confirmed_ref():
    return (
        select(Booking.reference)
        .where(Booking.id == PlanItem.booking_id, Booking.state == "confirmed")
        .scalar_subquery()
    )


async def _load(s, user: User, from_date: date, to_date: date) -> list[tuple[PlanItem, bool, str | None]]:
    lo, hi = _day_bounds(from_date, to_date)
    rows = await s.execute(
        select(PlanItem, _booked_clause(), _confirmed_ref())
        .where(
            PlanItem.user_id == user.id,
            PlanItem.status.in_(VISIBLE),
            PlanItem.starts_at >= lo,
            PlanItem.starts_at < hi,
        )
        .order_by(PlanItem.starts_at, PlanItem.id)
    )
    return [(item, bool(booked), ref) for item, booked, ref in rows.all()]


def _as_dict(item: PlanItem, booked: bool, ref: str | None = None) -> dict[str, Any]:
    return {
        "item_id": item.id,
        "title": item.title,
        "kind": item.kind,
        "date": item.starts_at.astimezone(IST).date().isoformat(),
        "start": _hhmm(item.starts_at),
        "end": _hhmm(_end(item)),
        "place_name": item.place_name,
        "status": item.status,
        "booked": booked,
        "reference": ref,
    }


async def get_items(user: User, from_date: date, to_date: date) -> list[dict[str, Any]]:
    """Items in [from_date, to_date] (IST days), planned or booked (not cancelled, not photo drafts), ordered
    by start. Each dict has item_id, title, kind, date, start, end (HH:MM local), place_name, status,
    booked (bool: confirmed booking attached), reference (the place's booking code or None)."""
    async with db.session() as s, s.begin():
        return [_as_dict(*row) for row in await _load(s, user, from_date, to_date)]


def _same_place(a: PlanItem, b: PlanItem) -> bool:
    key_a, key_b = a.place_id or a.place_name, b.place_id or b.place_name
    return key_a is not None and key_a == key_b


def _clashes(item: PlanItem, others: list[PlanItem]) -> list[dict[str, Any]]:
    out = []
    start, end = item.starts_at, _end(item)
    for o in others:
        o_start, o_end = o.starts_at, _end(o)
        overlap = o_start < end and start < o_end
        # Travel gap, checked both ways: the next thing starts < 30 min after the previous one ends elsewhere.
        tight = not _same_place(item, o) and (
            end <= o_start < end + TRAVEL_GAP or o_end <= start < o_end + TRAVEL_GAP
        )
        if overlap or tight:
            out.append({"item_id": o.id, "title": o.title, "start": _hhmm(o_start), "end": _hhmm(o_end)})
    return out


async def save_item(
    user: User,
    *,
    title: str,
    kind: str,
    day: date,
    start: dtime,
    end: dtime | None = None,
    place_id: str | None = None,
    place_name: str | None = None,
    item_id: int | None = None,
) -> dict[str, Any]:
    """Add, or update `item_id`. Returns {"item_id", "clashes": [...]} or {"error": "..."}.
    A booked item may change only its title (error BOOKED otherwise)."""
    starts_at = _utc(day, start)
    if end is None:
        ends_at = starts_at + timedelta(minutes=DEFAULT_MINUTES.get(kind, OTHER_MINUTES))
    else:
        ends_at = _utc(day, end)
        if ends_at <= starts_at:  # "22:00 to 01:00" ends the next day
            ends_at += timedelta(days=1)

    async with db.session() as s, s.begin():
        if place_id and not place_name:
            place_name = await s.scalar(select(Place.name).where(Place.place_id == place_id))

        if item_id is None:
            item = PlanItem(
                user_id=user.id,
                title=title,
                kind=kind,
                starts_at=starts_at,
                ends_at=ends_at,
                place_id=place_id,
                place_name=place_name,
            )
            s.add(item)
        else:
            row = (
                await s.execute(
                    select(PlanItem, _booked_clause())
                    .where(PlanItem.id == item_id, PlanItem.user_id == user.id, PlanItem.status.in_(VISIBLE))
                    .with_for_update(of=PlanItem)
                )
            ).first()
            if row is None:
                return {"error": "not_found"}
            item, booked = row
            if booked:
                moved = (
                    starts_at != item.starts_at
                    or (end is not None and ends_at != _end(item))
                    or (place_id is not None and place_id != item.place_id)
                )
                if moved:
                    return {"error": BOOKED}
                item.title = title
            else:
                item.title, item.kind, item.starts_at, item.ends_at = title, kind, starts_at, ends_at
                if place_id is not None or place_name is not None:
                    item.place_id, item.place_name = place_id, place_name
        await s.flush()

        day_items = await _load(s, user, day - timedelta(days=1), day + timedelta(days=1))
        others = [o for o, *_ in day_items if o.id != item.id]
        return {"item_id": item.id, "clashes": _clashes(item, others)}


async def remove_item(user: User, item_id: int) -> dict[str, Any]:
    """Cancel an item. Returns {"removed": True}, {"error": "not_found"}, or {"error": BOOKED} for an
    upcoming item with a confirmed booking (left as it is; cancelling it takes a call)."""
    async with db.session() as s, s.begin():
        row = (
            await s.execute(
                select(PlanItem, _booked_clause())
                .where(PlanItem.id == item_id, PlanItem.user_id == user.id, PlanItem.status != "cancelled")
                .with_for_update(of=PlanItem)
            )
        ).first()
        if row is None:
            return {"error": "not_found"}
        item, booked = row
        if booked and item.starts_at > now_utc():
            return {"error": BOOKED}
        item.status = "cancelled"
        return {"removed": True}


def _service_kind(service: str | None) -> str:
    """The plan item kind of a booking: a table is a meal (service None)."""
    if service is None:
        return "meal"
    words = service.lower()
    return "haircut" if any(w in words for w in ("hair", "barber", "shave", "beard")) else "appointment"


def _service_title(service: str, place_name: str | None) -> str:
    """ "a haircut" at "Cloud 9" -> "Haircut at Cloud 9"."""
    what = service.removeprefix("a ").removeprefix("an ").removeprefix("the ").strip()
    what = what[:1].upper() + what[1:]
    return f"{what} at {place_name}" if place_name else what


async def add_booked_item(booking: Booking, agreed: dtime) -> int:
    """For a confirmed booking: create a `booked` item at the agreed time (a meal for a table, else titled
    from the service), replacing a `planned` item the planner saved for the same slot and place, and return
    its ID."""
    starts_at = _utc(booking.local_date, agreed)
    kind = _service_kind(booking.service)
    async with db.session() as s, s.begin():
        existing = await s.scalar(
            select(PlanItem.id).where(PlanItem.booking_id == booking.id, PlanItem.status == "booked")
        )
        if existing is not None:  # a retried call_result event
            return existing

        # "Same slot": the planner's planned item of this kind at this place, starting within 90 minutes of
        # the agreed time (it was saved for the requested time, the table may be at the fallback time).
        planned = (
            await s.scalars(
                select(PlanItem)
                .where(
                    PlanItem.user_id == booking.user_id,
                    PlanItem.status == "planned",
                    PlanItem.kind == kind,
                    PlanItem.place_id == booking.place_id,
                    PlanItem.starts_at.between(
                        starts_at - timedelta(minutes=90), starts_at + timedelta(minutes=90)
                    ),
                )
                .with_for_update()
            )
        ).all()
        place_name = await s.scalar(select(Place.name).where(Place.place_id == booking.place_id))
        for p in planned:
            p.status = "cancelled"
        # Keep the planner's (user-language) title when there was one; else the place name.
        if planned:
            title = planned[0].title
        elif booking.service:
            title = _service_title(booking.service, place_name)
        else:
            title = place_name or ""
        item = PlanItem(
            user_id=booking.user_id,
            title=title,
            kind=kind,
            starts_at=starts_at,
            ends_at=starts_at + timedelta(minutes=DEFAULT_MINUTES.get(kind, OTHER_MINUTES)),
            place_id=booking.place_id,
            place_name=place_name or (planned[0].place_name if planned else None),
            status="booked",
            booking_id=booking.id,
            source="booking",
        )
        s.add(item)
        await s.flush()
        return item.id


def _line(item: dict[str, Any]) -> str:
    place = item["place_name"]
    suffix = f" ({place})" if place and place not in item["title"] else ""
    return f"{item['start']}  {item['title']}{suffix}"


async def send_day_plan(user: User, day: date, mark_sent: bool) -> None:
    """Send the day's plan as text and a Bulbul voice note. mark_sent sets users.last_plan_date."""
    items = await get_items(user, day, day)
    date_text = i18n.fmt_date(day, user.lang)
    if not items:
        text = await i18n.t("plan.empty", user.lang, user.script, date=date_text)
        spoken = text
    else:
        lines = []
        for it in items:
            lines.append(_line(it))
            if it["booked"]:
                key = "plan.booked_line" if it["kind"] == "meal" else "plan.booked_line_any"
                booked_line = await i18n.t(key, user.lang, user.script)
                if it["reference"]:
                    ref = await i18n.t("booking.reference", user.lang, user.script, ref=it["reference"])
                    booked_line += f" · {ref}"
                lines.append(f"    {booked_line}")
        header = await i18n.t("plan.header", user.lang, user.script, date=date_text)
        text = "\n".join([header, "", *lines])
        intro = await i18n.t("plan.voice_intro", user.lang, user.script, date=date_text)
        spoken = _fit("\n".join([intro, *lines]))
    await telegram.send_message(user.tg_chat_id, text)

    if user.lang in sarvam.VOICE:  # Bulbul speaks only the 11 core languages
        try:
            audio = await sarvam.speak(spoken, user.lang)
            await telegram.send_voice(user.tg_chat_id, audio)
        except (
            Exception
        ) as e:  # text plan already sent; the error text could quote the plan, so log the type only
            log.warning("plan voice failed for user %s: %s", user.id, type(e).__name__)

    if mark_sent:
        async with db.session() as s, s.begin():
            await s.execute(update(User).where(User.id == user.id).values(last_plan_date=day))
        user.last_plan_date = day


def _fit(text: str) -> str:
    """Cut at a line break so the spoken plan stays under Bulbul's input limit."""
    if len(text) <= VOICE_MAX_CHARS:
        return text
    cut = text.rfind("\n", 0, VOICE_MAX_CHARS)
    return text[: cut if cut > 0 else VOICE_MAX_CHARS]


# --- reminders -----------------------------------------------------------------------------------


async def enqueue_reminders() -> int:
    """Clock job: queue one reminder for each planned or booked item starting in the next few minutes.
    The key holds the start time, so a moved item gets a fresh reminder and the old one is skipped."""
    now = now_utc()
    soon = now + timedelta(minutes=get_settings().remind_minutes)
    async with db.session() as s, s.begin():
        rows = (await s.execute(
            select(PlanItem.id, PlanItem.user_id, PlanItem.starts_at)
            .where(PlanItem.status.in_(VISIBLE), PlanItem.starts_at > now, PlanItem.starts_at <= soon)
        )).all()
        n = 0
        for item_id, user_id, starts_at in rows:
            at = starts_at.isoformat()
            n += await worker.enqueue(s, source_id=f"remind:{item_id}:{at}", kind="reminder", user_id=user_id,
                                      payload={"item_id": item_id, "starts_at": at})
        return n


async def handle_reminder(event: Event) -> None:
    """Send the reminder as text and, in a Bulbul language, a voice note; skip it if the item was cancelled,
    moved or has already started."""
    p = event.payload
    async with db.session() as s:
        user = await s.get(User, event.user_id)
        row = (await s.execute(
            select(PlanItem, _booked_clause(), _confirmed_ref())
            .where(PlanItem.id == p["item_id"], PlanItem.user_id == event.user_id,
                   PlanItem.status.in_(VISIBLE))
        )).first()
    if user is None or row is None:
        return
    item, booked, ref = row
    if item.starts_at != datetime.fromisoformat(p["starts_at"]) or item.starts_at <= now_utc():
        return
    minutes = max(1, round((item.starts_at - now_utc()).total_seconds() / 60))
    header = await i18n.t("reminder.soon", user.lang, user.script, minutes=minutes)
    lines = [header, "", _line(_as_dict(item, booked, ref))]
    if ref:
        lines.append(await i18n.t("booking.reference", user.lang, user.script, ref=ref))
    text = "\n".join(lines)
    await telegram.send_message(user.tg_chat_id, text)
    if user.lang in sarvam.VOICE:
        try:
            await telegram.send_voice(user.tg_chat_id, await sarvam.speak(text, user.lang))
        except Exception as e:  # noqa: BLE001 - the text reminder is already sent
            log.warning("reminder voice failed for user %s: %s", user.id, type(e).__name__)
