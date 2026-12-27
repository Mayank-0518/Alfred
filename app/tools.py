"""The functions the planner may call (Planner package; docs/design.md §6.4).

Each tool has one pydantic model: it validates the model's arguments here and is the JSON Schema that
scripts/deploy_agent.py declares on the agent. The user always comes from the session, never from arguments.
"""

import datetime as dt
import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import select, update

from app import bookings, db, places, plan
from app.config import get_settings
from app.db import Place, Search, User
from app.errors import PermanentError
from app.ist import now_utc, today_ist

log = logging.getLogger("tools")

REF_PATTERN = r"^s\d+\.\d+$"
REF_MAX_AGE = timedelta(hours=24)
DEFAULT_MINUTES = {"meal": 90, "haircut": 45}  # anything else: 60


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchPlaces(_Args):
    """Find real places (restaurants, cafes, salons, clinics, shops, cinemas, hotels, garages) with opening
    hours and whether we can phone them. Returns refs like "s41.1" to use with save_plan_item, propose_booking
    and ask_place."""

    kind: str = Field(
        max_length=40,
        description="restaurant, cafe, salon, clinic, electronics shop, cinema, hotel, car service, ...",
    )
    query: str = Field(min_length=1, max_length=200, description="e.g. 'rooftop Chinese'")
    area: str | None = Field(None, max_length=200, description="Neighbourhood and city; default: home area")
    date: dt.date | None = Field(None, description="Day of the visit, YYYY-MM-DD")
    time: dt.time | None = Field(None, description="Time of the visit, HH:MM 24-hour")
    party_size: int | None = Field(None, ge=1, le=20)
    budget_per_person: int | None = Field(None, ge=0, le=100000, description="Rupees per person")


class GetPlan(_Args):
    """The user's plan items between two days (inclusive), with item_id, times, place and booking status."""

    from_date: dt.date = Field(description="YYYY-MM-DD")
    to_date: dt.date = Field(description="YYYY-MM-DD")

    @model_validator(mode="after")
    def _range(self) -> "GetPlan":
        if not timedelta(0) <= self.to_date - self.from_date <= timedelta(days=31):
            raise ValueError("to_date must be on or after from_date, at most 31 days later")
        return self


class SavePlanItem(_Args):
    """Add an item to the plan, or change one (give item_id). Use for anything that needs no phone call.
    Reports clashes with other items."""

    title: str = Field(min_length=1, max_length=200)
    kind: Literal["meal", "haircut", "appointment", "event", "errand", "other"]
    date: dt.date = Field(description="YYYY-MM-DD")
    start_time: dt.time = Field(description="HH:MM 24-hour")
    end_time: dt.time | None = Field(None, description="HH:MM 24-hour; default by kind")
    place_ref: str | None = Field(None, pattern=REF_PATTERN, description="A ref from search_places")
    item_id: int | None = Field(None, description="To change an existing item")


class RemovePlanItem(_Args):
    """Cancel a plan item by item_id (from get_plan). A booked table is cancelled only by
    propose_booking_change."""

    item_id: int


class ProposeBooking(_Args):
    """Ask the user to approve a phone call to book a table or any appointment (haircut, doctor, car service,
    ...). Shows the user Book / Don't book buttons; the call happens only after they approve. Does not book
    anything by itself."""

    place_ref: str = Field(pattern=REF_PATTERN, description="A ref from search_places")
    date: dt.date = Field(description="YYYY-MM-DD")
    time: dt.time = Field(description="HH:MM 24-hour")
    service: str | None = Field(
        None, max_length=80,
        description="What to book, in spoken English, e.g. 'a haircut', 'a doctor's appointment'; "
        "leave out for a restaurant table",
    )
    party_size: int | None = Field(None, ge=1, le=20, description="Needed for a table; optional otherwise")
    fallback_time: dt.time | None = Field(None, description="Acceptable other time, within 90 minutes")
    note: str | None = Field(None, max_length=100, description="e.g. 'window seat'")


class ProposeBookingChange(_Args):
    """Ask the user to approve a phone call to cancel a booked table, or to move it to another date or time.
    item_id is a booked item from get_plan. Shows the user Book / Don't book buttons; the call happens only
    after they approve. Changes nothing by itself."""

    item_id: int
    action: Literal["cancel", "move"]
    date: dt.date | None = Field(None, description="move only: new day, YYYY-MM-DD; default: same day")
    time: dt.time | None = Field(None, description="move only: new time, HH:MM 24-hour; default: same time")
    fallback_time: dt.time | None = Field(None, description="move only: acceptable other time, within 90 min")

    @model_validator(mode="after")
    def _slot(self) -> "ProposeBookingChange":
        given = (self.date, self.time, self.fallback_time) != (None, None, None)
        if self.action == "cancel" and given:
            raise ValueError("cancel takes only item_id")
        if self.action == "move" and self.date is None and self.time is None:
            raise ValueError("move needs a new date or time")
        return self


class AskPlace(_Args):
    """Ask the user to approve a phone call that asks a place one question (stock, free slots, prices,
    timings, ...). Shows the user Yes / Don't call buttons; the call happens only after they approve, and our
    system sends the user the answer. Books nothing."""

    place_ref: str = Field(pattern=REF_PATTERN, description="A ref from search_places")
    question: str = Field(
        min_length=3, max_length=300,
        description="One question in spoken English, e.g. 'Do you have the iPhone 16 in stock?'",
    )


class UpdateProfile(_Args):
    """Save the user's home area or the time of their morning plan."""

    area: str | None = Field(None, min_length=2, max_length=200, description="Neighbourhood and city")
    plan_time: dt.time | None = Field(None, description="HH:MM 24-hour")

    @model_validator(mode="after")
    def _something(self) -> "UpdateProfile":
        if self.area is None and self.plan_time is None:
            raise ValueError("give area or plan_time")
        return self


# --- the tools -----------------------------------------------------------------------------------


def _err(code: str, **extra: Any) -> dict[str, Any]:
    return {"error": code, **extra}


async def _resolve_ref(user: User, ref: str) -> Place | None:
    """A place from one of this user's searches of the last 24 hours; None for anything else."""
    m = re.fullmatch(r"s(\d+)\.(\d+)", ref)
    if not m:
        return None
    search_id, n = int(m[1]), int(m[2])
    async with db.session() as s:
        search = await s.scalar(
            select(Search).where(
                Search.id == search_id, Search.user_id == user.id, Search.created_at > now_utc() - REF_MAX_AGE
            )
        )
        if search is None or not 1 <= n <= len(search.place_ids):
            return None
        return await s.get(Place, search.place_ids[n - 1])


async def search_places(user: User, a: SearchPlaces) -> dict[str, Any]:
    area = a.area or user.area
    if not area:
        return _err("need_area")
    async with db.session() as s, s.begin():
        used = await db.bump_usage(s, user.id, today_ist(), "search")
    if used > get_settings().limit_searches:
        return _err("daily_search_limit_reached")
    found = await places.find(
        a.query, area, day=a.date, at=a.time, party_size=a.party_size,
        budget_per_person=a.budget_per_person, request_text=f"{a.kind}: {a.query}",
    )
    found_places = found.get("places") or []
    where = {k: found[k] for k in ("searched_near", "error") if found.get(k)}
    if not found_places:
        return {"results": [], **where}
    async with db.session() as s, s.begin():
        search = Search(
            user_id=user.id, query=a.model_dump(mode="json"), place_ids=[p["place_id"] for p in found_places]
        )
        s.add(search)
        await s.flush()
    refs = {p["place_id"]: f"s{search.id}.{n}" for n, p in enumerate(found_places, 1)}
    out: dict[str, Any] = {
        "results": [{"ref": refs[p["place_id"]], **{k: v for k, v in p.items() if k != "place_id"}}
                    for p in found_places]
    }
    out.update(where)
    if (rec := found.get("recommended_place_id")) in refs:
        out["recommended"] = refs[rec]
    return out


async def get_plan(user: User, a: GetPlan) -> dict[str, Any]:
    return {"items": await plan.get_items(user, a.from_date, a.to_date)}


async def save_plan_item(user: User, a: SavePlanItem) -> dict[str, Any]:
    place_id = place_name = None
    if a.place_ref:
        place = await _resolve_ref(user, a.place_ref)
        if place is None:
            return _err("unknown_place_ref")
        place_id, place_name = place.place_id, place.name
    end = a.end_time
    if end is None and a.item_id is None:
        start = dt.datetime.combine(a.date, a.start_time)
        end_at = start + timedelta(minutes=DEFAULT_MINUTES.get(a.kind, 60))
        # shortcut: an item running past midnight ends at 23:59, fine for a day planner; store a duration if
        # overnight items matter.
        end = end_at.time() if end_at.date() == a.date else dt.time(23, 59)
    return await plan.save_item(
        user, title=a.title, kind=a.kind, day=a.date, start=a.start_time, end=end,
        place_id=place_id, place_name=place_name, item_id=a.item_id,
    )


async def remove_plan_item(user: User, a: RemovePlanItem) -> dict[str, Any]:
    return await plan.remove_item(user, a.item_id)


async def propose_booking(user: User, a: ProposeBooking) -> dict[str, Any]:
    place = await _resolve_ref(user, a.place_ref)
    if place is None:
        return _err("unknown_place_ref")
    return await bookings.propose(
        user, place_id=place.place_id, day=a.date, at=a.time, party_size=a.party_size,
        fallback=a.fallback_time, note=a.note, service=a.service,
    )


async def ask_place(user: User, a: AskPlace) -> dict[str, Any]:
    place = await _resolve_ref(user, a.place_ref)
    if place is None:
        return _err("unknown_place_ref")
    return await bookings.propose_inquiry(user, place_id=place.place_id, question=a.question)


async def propose_booking_change(user: User, a: ProposeBookingChange) -> dict[str, Any]:
    return await bookings.propose_change(
        user, item_id=a.item_id, action=a.action, day=a.date, at=a.time, fallback=a.fallback_time
    )


async def update_profile(user: User, a: UpdateProfile) -> dict[str, Any]:
    changes: dict[str, Any] = {}
    if a.area is not None:
        changes["area"] = a.area.strip()
    if a.plan_time is not None:
        changes["plan_time"] = a.plan_time.replace(second=0, microsecond=0)
    async with db.session() as s, s.begin():
        await s.execute(update(User).where(User.id == user.id).values(**changes))
    for k, v in changes.items():
        setattr(user, k, v)
    return {"updated": {k: str(v) if k == "plan_time" else v for k, v in changes.items()}}


Tool = Callable[[User, Any], Awaitable[dict[str, Any]]]

TOOLS: dict[str, tuple[type[_Args], Tool]] = {
    "search_places": (SearchPlaces, search_places),
    "get_plan": (GetPlan, get_plan),
    "save_plan_item": (SavePlanItem, save_plan_item),
    "remove_plan_item": (RemovePlanItem, remove_plan_item),
    "propose_booking": (ProposeBooking, propose_booking),
    "propose_booking_change": (ProposeBookingChange, propose_booking_change),
    "ask_place": (AskPlace, ask_place),
    "update_profile": (UpdateProfile, update_profile),
}


def _dump(result: dict[str, Any]) -> str:
    return json.dumps(result, ensure_ascii=False, default=str)


async def dispatch(user: User, name: str, args: dict[str, Any]) -> tuple[str, bool]:
    """Run one tool for the session's owner. Returns (JSON output, is_error)."""
    entry = TOOLS.get(name)
    if entry is None:
        return _dump(_err("unknown_tool")), True
    model, fn = entry
    try:
        parsed = model.model_validate(args)
    except ValidationError as err:
        details = [f"{'.'.join(map(str, e['loc'])) or 'arguments'}: {e['msg']}" for e in err.errors()]
        return _dump(_err("invalid_arguments", details=details)), True
    try:
        result = await fn(user, parsed)
    except PermanentError:
        raise
    except Exception as err:  # noqa: BLE001 - an outside API failed; the planner explains and carries on
        log.warning("tool %s failed: %s", name, type(err).__name__)
        return _dump(_err("tool_failed")), True
    return _dump(result), "error" in result
